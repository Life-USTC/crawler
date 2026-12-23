from __future__ import annotations

import asyncio
import hashlib
import json
import mimetypes
import os
import tempfile
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from functools import cache
from io import BytesIO
from itertools import batched
from pathlib import Path
from stat import S_ISREG
from typing import Any
from urllib.parse import urlsplit
from zipfile import ZIP_DEFLATED, ZIP_STORED, BadZipFile, ZipFile
from zlib import error as ZlibError

from sqlalchemy import delete, func, or_, select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from .archive_paths import archive_file, archive_path
from .canonicalize import (
    asset_path_for_suffix,
    document_asset_url,
    document_download_error,
    document_download_file_error,
    download_media_type,
    download_media_type_file,
    host_matches,
    looks_like_asset,
    looks_like_binary,
    normalize_url,
    same_origin,
)
from .db import ALEMBIC_HEAD, Database, upgrade_database
from .db.assets import PublicAsset, article_assets, downloaded_documents, public_article_assets
from .db.core import CoreConnection, RowMapping
from .db.models import (
    Article,
    ArticleAsset,
    ArticleMedia,
    Asset,
    Frontier,
    Media,
    Page,
    Source,
    SyncRun,
)
from .markdown import (
    html_to_markdown,
    image_source_hash,
    image_source_urls,
    vsb_undefined_image_urls,
)
from .models import (
    ArticleDocument,
    ImageRef,
    PageDocument,
    SourceConfig,
    sanitize_article_document,
    sanitize_json_value,
)
from .publication import (
    PublicationType,
    classifier_version_for_type,
    classify_publication,
)
from .routing import SMILE_SOURCE_ID, is_smile_word_form, source_id_for_url
from .scoring import (
    MIN_ARTICLE_LINK_SIGNAL,
    article_link_count,
    is_archive_listing,
    score_page,
    url_priority,
)
from .sync.models import MAX_OBJECT_SIZE, TombstonePublication
from .sync.outbox import IngestionOutbox

_HTTP_LISTING_TWIN_NOTE = "incremental skip: verified HTTP/HTTPS listing twin -> "
_HTTP_LISTING_TWIN_RECHECK_SECONDS = 7 * 24 * 60 * 60
_OPEN_XML_MIME_PREFIX = "application/vnd.openxmlformats-officedocument."


def _empty_source_sync_counts() -> dict[str, Any]:
    return {
        "sync_outbox_events": 0,
        "sync_acked_events": 0,
        "sync_pending_events": 0,
        "sync_failed_events": 0,
        "sync_other_events": 0,
        "latest_sync_ack_at": None,
        "latest_sync_ack_event_id": None,
        "oldest_pending_event_created_at": None,
        "latest_sync_failure_at": None,
        "last_acked_event_lag_seconds": None,
    }


def sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _verified_legacy_office_mime(url: str, declared: str, body: bytes) -> str:
    # Probe independently of old Office labels, which may be wrong even when the ZIP is valid.
    mime = download_media_type(url, "application/octet-stream", body)
    if not mime.startswith(_OPEN_XML_MIME_PREFIX) or (
        download_media_type(url, declared, body) != mime
    ):
        return ""
    try:
        with ZipFile(BytesIO(body)) as package:
            members = package.infolist()
            if (
                len({member.filename for member in members}) != len(members)
                or sum(member.file_size for member in members) > MAX_OBJECT_SIZE
                or any(member.compress_type not in {ZIP_STORED, ZIP_DEFLATED} for member in members)
            ):
                return ""
            return mime if package.testzip() is None else ""
    except (
        BadZipFile,
        EOFError,
        NotImplementedError,
        OSError,
        RuntimeError,
        ValueError,
        ZlibError,
    ):
        return ""


def _canonical_url_rank(url: str) -> tuple[int, str]:
    """Rank duplicate-content URLs: https first, then lexicographic order."""
    return (0 if url.startswith("https://") else 1, url)


def _atomic_write_bytes(target: Path, body: bytes) -> None:
    """Write bytes to a temp file, fsync, then atomically replace the target.

    A killed process must never leave a half-written file at the final path;
    torn files previously poisoned the content-addressed media/page stores.
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(prefix=f".{target.name}.", dir=target.parent)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(body)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)


def _write_bundle_bytes(target: Path, body: bytes) -> None:
    """Keep matching regular files, restoring missing or stale ones atomically."""
    try:
        current = target.lstat()
        if S_ISREG(current.st_mode) and current.st_nlink == 1 and current.st_size == len(body):
            with target.open("rb") as handle:
                if handle.read(len(body) + 1) == body:
                    return
    except OSError:
        # Missing or unreadable files still go through the atomic write path.
        pass
    _atomic_write_bytes(target, body)


@dataclass(frozen=True)
class _PreparedAssetFile:
    local_path: Path | None
    mime_type: str
    digest: str
    size: int
    error: str


def _prepare_asset_file(
    data_dir: Path, url: str, source: Path, mime_type: str
) -> _PreparedAssetFile:
    local_path: Path | None = None
    digest = ""
    size = 0
    error = ""
    try:
        preserve_source = source.resolve().is_relative_to((data_dir / "assets").resolve())
    except OSError:
        preserve_source = False
    try:
        with source.open("rb") as handle:
            head = handle.read(65_536)
            handle.seek(0)
            digest_builder = hashlib.sha256()
            while chunk := handle.read(1024 * 1024):
                size += len(chunk)
                digest_builder.update(chunk)
        digest = digest_builder.hexdigest() if size else ""
        error = "empty response body" if not size else ""
        if size > MAX_OBJECT_SIZE:
            error = f"body exceeds {MAX_OBJECT_SIZE} bytes"
        error = error or document_download_file_error(url, source, head)
        if size and not error:
            mime_type = download_media_type_file(url, mime_type, source, head)
            extension = (
                mimetypes.guess_extension(mime_type.split(";", 1)[0])
                or Path(asset_path_for_suffix(urlsplit(url).path)).suffix.lower()
                or ".bin"
            )
            extension = extension if len(extension) <= 8 else ".bin"
            local_path = data_dir / "assets" / digest[:2] / f"{digest}{extension}"
            try:
                preserve_source = source.resolve() == local_path.resolve()
            except OSError:
                preserve_source = source == local_path
            local_path.parent.mkdir(parents=True, exist_ok=True)
            if local_path.exists():
                existing_hash = hashlib.sha256()
                existing_size = 0
                with local_path.open("rb") as handle:
                    while chunk := handle.read(1024 * 1024):
                        existing_size += len(chunk)
                        existing_hash.update(chunk)
                if existing_size != size or existing_hash.hexdigest() != digest:
                    raise RuntimeError(f"content-addressed asset collision: {local_path}")
            elif preserve_source:
                error = "asset source is already archived under a different path"
                local_path = None
            else:
                os.replace(source, local_path)
    except OSError as exc:
        error = f"asset file error: {type(exc).__name__}"
        local_path = None
    finally:
        try:
            if not preserve_source:
                source.unlink(missing_ok=True)
        except OSError:
            pass
    return _PreparedAssetFile(local_path, mime_type, digest, size, error)


def article_bundle_key(url: str) -> str:
    """Return the stable archive identity for one article URL."""
    return sha256_bytes(url.encode("utf-8", errors="replace"))


def article_bundle_path(data_dir: str | Path, url: str, suffix: str = ".json") -> Path:
    return Path(data_dir) / "articles" / f"{article_bundle_key(url)}{suffix}"


def _image_records(images: list[ImageRef]) -> list[dict[str, str]]:
    return [
        {"url": image.url, "alt": image.alt, "title": image.title, "caption": image.caption}
        for image in images
    ]


def _bundle_image_refs(data_dir: str | Path, article_url: str) -> list[ImageRef] | None:
    """Read source image metadata from an article bundle when available."""

    bundle = article_bundle_path(data_dir, article_url)
    if not bundle.is_file():
        return None
    try:
        payload = json.loads(bundle.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None
    values = payload.get("images") if isinstance(payload, dict) else None
    if not isinstance(values, list):
        return None
    return [
        ImageRef(
            url=str(value["url"]),
            alt=str(value.get("alt") or ""),
            title=str(value.get("title") or ""),
            caption=str(value.get("caption") or ""),
            article_url=article_url,
        )
        for value in values
        if isinstance(value, dict) and value.get("url")
    ]


def _clear_vsb_placeholder_labels(image: ImageRef, placeholder_urls: set[str]) -> ImageRef:
    if (
        image.url not in placeholder_urls
        or image.alt.strip() != "undefined"
        or image.title.strip() not in {"", "undefined"}
    ):
        return image
    return replace(image, alt="", title="")


def _article_image_refs(
    data_dir: str | Path,
    article_url: str,
    body_html: str,
    source_page_url: str,
    publication_images_json: str | None,
) -> list[ImageRef]:
    """Preserve registered previews even when they came from outside the body HTML."""
    placeholder_urls = vsb_undefined_image_urls(body_html, source_page_url or article_url)
    if publication_images_json is not None:
        return [
            _clear_vsb_placeholder_labels(
                ImageRef(article_url=article_url, **record), placeholder_urls
            )
            for record in json.loads(publication_images_json)
        ]
    return _body_image_refs(
        article_url,
        body_html,
        source_page_url,
        _bundle_image_refs(data_dir, article_url) or [],
        placeholder_urls=placeholder_urls,
    )


def _body_image_refs(
    article_url: str,
    body_html: str,
    source_page_url: str,
    metadata: list[ImageRef],
    *,
    placeholder_urls: set[str] | None = None,
) -> list[ImageRef]:
    """Legacy reads and explicit Markdown repairs use the normalized body as authority."""
    by_url = {}
    for image in metadata:
        # Match build_publication's first occurrence rule for captions.
        by_url.setdefault(image.url, image)
    base_url = source_page_url or article_url
    placeholder_urls = (
        placeholder_urls
        if placeholder_urls is not None
        else vsb_undefined_image_urls(body_html, base_url)
    )
    result = []
    for url in image_source_urls(body_html, base_url=base_url):
        image = by_url.get(url)
        if image is None:
            result.append(ImageRef(url=url, article_url=article_url))
            continue
        result.append(_clear_vsb_placeholder_labels(image, placeholder_urls))
    return result


def utc_now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


# A frontier row that failed transiently (503, robots outage, body limit on a
# restarted server) used to stay 'error' forever.  Rediscovery revives it a
# bounded number of times before switching to a weekly retry on shallow rediscovery.
MAX_FRONTIER_ATTEMPTS = 5
EXHAUSTED_RETRY_DELAY = timedelta(days=7)
_CURRENT_LISTING_KINDS = {"news_listing", "feed"}
_TRANSIENT_FETCH_ERRORS = {
    "ConnectError",
    "ConnectTimeout",
    "PoolTimeout",
    "ProxyError",
    "ReadError",
    "ReadTimeout",
    "RemoteProtocolError",
    "WriteError",
    "WriteTimeout",
}
_ZHC_REFRESH_NOTE = "ZHC rolling refresh "


def zhc_frontier_refresh_day(note: str | None) -> date | None:
    """Read the pinned date kept with a pending ZHC frontier entry."""
    if not note or not note.startswith(_ZHC_REFRESH_NOTE):
        return None
    try:
        return date.fromisoformat(note.removeprefix(_ZHC_REFRESH_NOTE).partition("\n")[0])
    except ValueError:
        return None


def _is_transient_fetch_error(error: str) -> bool:
    error_type, separator, _ = error.partition(":")
    return bool(separator and error_type in _TRANSIENT_FETCH_ERRORS)


@dataclass(slots=True)
class ArticleSyncSnapshot:
    """An article and its local attachment objects for one sync chunk."""

    article: ArticleDocument
    asset_paths: dict[str, tuple[str, str]]
    missing_assets: bool = False
    has_image_registry: bool = False

    def assets_for_sync(self) -> dict[str, tuple[str, str]]:
        if self.missing_assets:
            raise FileNotFoundError("downloaded attachment missing from archive")
        return self.asset_paths


class Store:
    def __init__(self, db_path: str | Path, data_dir: str | Path | None = None) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.data_dir = Path(data_dir) if data_dir else self.db_path.parent
        for child in ("pages", "media", "articles", "assets", "exports"):
            (self.data_dir / child).mkdir(parents=True, exist_ok=True)
        # A missing/empty file is safe to initialize.  Existing databases must
        # be upgraded explicitly with ``ustc-crawler db-upgrade`` so opening a
        # read/report command can never mutate a user's database unexpectedly.
        if not self.db_path.exists() or self.db_path.stat().st_size == 0:
            upgrade_database(self.db_path)
        self.database = Database(self.db_path, create_schema=False)
        self.database.assert_schema_head(ALEMBIC_HEAD)
        self._core = CoreConnection(self.database.engine)

    def close(self) -> None:
        self._core.close()
        self.database.close()

    def add_source(self, source: SourceConfig) -> None:
        self.add_sources([source])

    def add_sources(self, sources: Iterable[SourceConfig]) -> None:
        """Register one consistent configuration, preserving each source's creation time."""
        created = utc_now()
        rows = [
            {
                "id": source.id,
                "name": source.name,
                "organization_level": source.organization_level,
                "allowed_hosts": json.dumps(source.allowed_hosts, ensure_ascii=False),
                "blocked_hosts": json.dumps(source.blocked_hosts, ensure_ascii=False),
                "seed_urls": json.dumps(source.seed_urls, ensure_ascii=False),
                "aliases": json.dumps(source.aliases, ensure_ascii=False),
                "discovery_only": int(source.discovery_only),
                "max_images_per_page": source.max_images_per_page,
                "created_at": created,
            }
            for source in sources
        ]
        if not rows:
            return
        insert = sqlite_insert(Source.__table__)
        updates = {key: insert.excluded[key] for key in rows[0] if key not in {"id", "created_at"}}
        upsert = insert.on_conflict_do_update(
            index_elements=[Source.id],
            set_=updates,
            where=or_(
                *(Source.__table__.c[key].is_distinct_from(value) for key, value in updates.items())
            ),
        )
        with self.database.session_factory.begin() as session:
            session.execute(upsert, rows)

    def source_descriptor(self, source_id: str):
        """Return the persisted source snapshot used by ingestion batches."""

        from .sync.models import PublicationSourceDescriptor

        with self.database.session_factory() as session:
            row = session.get(Source, source_id)
            if row is None:
                raise KeyError(source_id)
            return PublicationSourceDescriptor(
                id=row.id,
                name=row.name,
                organizationLevel=row.organization_level,
                allowedHosts=json.loads(row.allowed_hosts),
                blockedHosts=json.loads(row.blocked_hosts),
                seedUrls=json.loads(row.seed_urls),
                aliases=json.loads(row.aliases),
                discoveryOnly=bool(row.discovery_only),
                maxImagesPerPage=row.max_images_per_page,
            )

    def enqueue(
        self,
        url: str,
        source_id: str,
        depth: int = 0,
        discovered_from: str = "",
        priority: int = 0,
        *,
        revive_current: bool = False,
        zhc_refresh_day: date | None = None,
    ) -> bool:
        refresh_note = _ZHC_REFRESH_NOTE + zhc_refresh_day.isoformat() if zhc_refresh_day else None
        cursor = self._core.execute(
            """INSERT OR IGNORE INTO frontier(url,source_id,depth,discovered_from,status,discovered_at,priority,last_error)
               VALUES(?,?,?,?, 'pending', ?, ?, ?)""",
            (url, source_id, depth, discovered_from, utc_now(), priority, refresh_note),
        )
        inserted = cursor.rowcount > 0
        if not inserted:
            # Only fresh shallow links can reopen exhausted errors. Keep the
            # attempt count so another failure immediately renews the cooldown.
            shallow = bool(discovered_from and 0 < depth <= 4)
            revived = self._core.execute(
                """UPDATE frontier SET source_id=?,depth=?,discovered_from=?,status='pending',
                   last_error=?,priority=MAX(priority, ?)
                   WHERE url=? AND (? OR COALESCE(last_error, '') NOT LIKE ?) AND (
                       (status='error' AND (attempts < ? OR
                           (? AND unixepoch(fetched_at) <= unixepoch(?))))
                       OR (? AND status='filtered'
                           AND last_error='incremental skip: undated deep link')
                       OR (? AND (
                           status='done'
                           OR (status='filtered' AND last_error LIKE '%incremental cutoff%')
                       ))
                       OR (? AND status='filtered' AND last_error LIKE ?)
                   )""",
                (
                    source_id,
                    depth,
                    discovered_from,
                    refresh_note or "",
                    priority,
                    url,
                    zhc_refresh_day is not None,
                    _ZHC_REFRESH_NOTE + "%",
                    MAX_FRONTIER_ATTEMPTS,
                    shallow,
                    (datetime.now().astimezone() - EXHAUSTED_RETRY_DELAY).isoformat(),
                    shallow,
                    revive_current,
                    zhc_refresh_day is not None,
                    _ZHC_REFRESH_NOTE + "%",
                ),
            )
            inserted = revived.rowcount > 0
        if not inserted:
            # A URL can first be discovered from a generic page and later from
            # a news/assignment page.  Keep the stronger priority while it is
            # still pending, without resetting a completed request.
            self._core.execute(
                "UPDATE frontier SET priority=MAX(priority, ?) WHERE url=? AND status='pending'",
                (priority, url),
            )
        self._core.commit()
        return inserted

    def pin_pending_zhc_refresh(self, url: str, parent: str, day: date) -> None:
        """Persist newly verified evidence on an existing pending listing link."""
        note = _ZHC_REFRESH_NOTE + day.isoformat()
        self._core.execute(
            """UPDATE frontier SET last_error=?
               WHERE url=? AND source_id='supplemental-zhc' AND discovered_from=?
                 AND status='pending' AND (COALESCE(last_error, '') NOT LIKE ? OR last_error < ?)""",
            (note, url, parent, _ZHC_REFRESH_NOTE + "%", note),
        )
        self._core.commit()

    def zhc_refresh_day(self, url: str) -> date | None:
        if not url.startswith("https://zhc.ustc.edu.cn/"):
            return None
        row = self._core.execute(
            "SELECT last_error FROM frontier WHERE url=? AND source_id='supplemental-zhc'", (url,)
        ).fetchone()
        return zhc_frontier_refresh_day(row[0]) if row else None

    def _frontier_reason(self, url: str, reason: str) -> str:
        """Keep a rolling refresh pinned through filtering and retryable errors."""
        if day := self.zhc_refresh_day(url):
            return f"{_ZHC_REFRESH_NOTE}{day.isoformat()}\n{reason}"
        return reason

    def enqueue_many(self, urls: Iterable[tuple[str, str, int, str]]) -> int:
        count = 0
        for url, source_id, depth, parent in urls:
            if self.enqueue(url, source_id, depth, parent):
                count += 1
        return count

    def set_frontier_source(self, url: str, source_id: str) -> None:
        """Update persisted URL ownership through the typed ORM layer."""

        with self.database.session_factory.begin() as session:
            row = session.get(Frontier, url)
            if row is not None:
                row.source_id = source_id

    def set_frontier_priority(self, url: str, priority: int) -> None:
        with self.database.session_factory.begin() as session:
            row = session.get(Frontier, url)
            if row is not None:
                row.priority = priority

    def page_snapshot(self, url: str) -> dict[str, Any] | None:
        """Return the fields needed by crawl scheduling without raw SQL access."""

        with self.database.session_factory() as session:
            row = session.get(Page, url)
            if row is None:
                return None
            return {
                "value_score": row.value_score,
                "page_kind": row.page_kind,
                "access_mode": row.access_mode,
            }

    def public_refresh_snapshot(self, url: str, source_id: str) -> RowMapping | None:
        """Read an exact, public capture and its existing article and frontier dates."""
        return self._core.execute(
            """SELECT p.final_url,p.page_kind,p.depth,p.fetched_at,p.raw_path,p.sha256,p.content_type,
                      a.published_at,a.updated_at,p.published_at AS page_published_at,
                      CASE WHEN f.status='done' THEN f.fetched_at END AS completed_at
               FROM pages p
               LEFT JOIN articles a ON a.url=p.url AND a.source_id=p.source_id
               LEFT JOIN frontier f ON f.url=p.url AND f.source_id=p.source_id
               WHERE p.url=? AND p.source_id=? AND p.status=200
                 AND p.access_mode='public' AND NOT p.blocked_by_robots""",
            (url, source_id),
        ).fetchone()

    def article_media_records(self, source_ids: set[str] | None = None) -> list[dict[str, Any]]:
        with self.database.session_factory() as session:
            query = (
                select(
                    ArticleMedia.article_url,
                    ArticleMedia.image_url,
                    ArticleMedia.alt,
                    ArticleMedia.title,
                    ArticleMedia.caption,
                )
                .join(Article, Article.url == ArticleMedia.article_url)
                .order_by(ArticleMedia.article_url, ArticleMedia.image_url)
            )
            if source_ids:
                query = query.where(Article.source_id.in_(source_ids))
            rows = session.execute(query).all()
            return [
                {
                    "article_url": row.article_url,
                    "image_url": row.image_url,
                    "alt": row.alt or "",
                    "title": row.title or "",
                    "caption": row.caption or "",
                }
                for row in rows
            ]

    def article_records_for_media(self, source_ids: set[str] | None = None) -> list[dict[str, Any]]:
        with self.database.session_factory() as session:
            query = select(Article.url, Article.content_hash).order_by(Article.url)
            if source_ids:
                query = query.where(Article.source_id.in_(source_ids))
            rows = session.execute(query).all()
            return [{"url": row.url, "content_hash": row.content_hash or ""} for row in rows]

    def media_snapshot(self, url: str) -> dict[str, Any] | None:
        with self.database.session_factory() as session:
            row = session.get(Media, url)
            if row is None:
                return None
            return {
                "url": row.url,
                "article_url": row.article_url or "",
                "source_page_url": row.source_page_url or "",
                "local_path": str(archive_path(self.data_dir, row.local_path))
                if row.local_path
                else "",
                "status": row.status,
                "size": row.size,
            }

    def start_sync_run(
        self,
        run_id: str,
        *,
        mode: str,
        source_config_revision: str = "",
        digest: str | None = None,
        started_at: str | None = None,
    ) -> None:
        now = started_at or utc_now()
        with self.database.session_factory.begin() as session:
            session.add(
                SyncRun(
                    id=run_id,
                    started_at=now,
                    mode=mode,
                    source_config_revision=source_config_revision,
                    digest=digest,
                    status="running",
                )
            )

    def finish_sync_run(
        self,
        run_id: str,
        *,
        status: str,
        pages: int = 0,
        articles: int = 0,
        media: int = 0,
        errors: int = 0,
        last_error: str = "",
    ) -> None:
        with self.database.session_factory.begin() as session:
            run = session.get(SyncRun, run_id)
            if run is None:
                raise KeyError(run_id)
            run.finished_at = utc_now()
            run.status = status
            run.pages = pages
            run.articles = articles
            run.media = media
            run.errors = errors
            run.last_error = last_error or None

    def reset_processing(self) -> None:
        self._core.execute("UPDATE frontier SET status='pending' WHERE status='processing'")
        self._core.commit()

    def last_seed_attempt(self, source_id: str, seed_urls: list[str]) -> int:
        """Return the last recorded attempt at a configured seed, in UTC seconds."""
        return self.last_seed_attempts(dict.fromkeys(seed_urls, source_id)).get(source_id, 0)

    def last_seed_attempts(self, owners: dict[str, str]) -> dict[str, int]:
        """Find each source's latest attempt, ignoring seeds that have changed owners."""
        attempts = dict.fromkeys(owners.values(), 0)
        with self.database.session_factory() as session:
            for urls in batched(owners, 500):
                query = select(
                    Frontier.url, Frontier.source_id, func.unixepoch(Frontier.fetched_at)
                ).where(Frontier.url.in_(urls))
                for url, source_id, attempted in session.execute(query):
                    if attempted is not None and owners[url] == source_id:
                        attempts[source_id] = max(attempts[source_id], attempted)
        return attempts

    def pending_listing_attempts(self, source_ids: set[str]) -> dict[str, int]:
        """Keep sources with overdue current channels eligible for the next budget."""
        if not source_ids:
            return {}
        marks = ",".join("?" for _ in source_ids)
        rows = self._core.execute(
            f"""SELECT p.source_id,p.url,unixepoch(p.fetched_at) AS attempted
                FROM pages p JOIN frontier f ON f.url=p.url
                WHERE p.source_id IN ({marks}) AND f.status='pending' AND f.source_id=p.source_id
                  AND p.depth <= 3 AND p.status=200 AND p.access_mode='public'
                  AND p.page_kind IN ('news_listing','feed')""",
            tuple(sorted(source_ids)),
        ).fetchall()
        attempts: dict[str, int] = {}
        for row in rows:
            if is_archive_listing(row["url"]):
                continue
            attempted = row["attempted"] or 0
            source_id = row["source_id"]
            attempts[source_id] = min(attempts.get(source_id, attempted), attempted)
        return attempts

    def recent_secondary_page_attempts(self, source_ids: set[str], since: int) -> dict[str, int]:
        """Find recent page requests without counting document-only recovery."""
        if not source_ids:
            return {}
        marks = ",".join("?" for _ in source_ids)
        # The source/time index stores the ISO timestamp, including its local
        # offset. Widen the index range by one date, then compare UTC seconds.
        first_day = datetime.fromtimestamp(since, UTC).date() - timedelta(days=1)
        rows = self._core.execute(
            f"""SELECT source_id,url,final_url,unixepoch(fetched_at) AS attempted
                FROM pages WHERE source_id IN ({marks})
                  AND fetched_at >= ? AND page_kind <> 'document'""",
            (*sorted(source_ids), first_day.isoformat()),
        ).fetchall()
        attempts: dict[str, int] = {}
        for row in rows:
            attempted = row["attempted"]
            if attempted is None or attempted < since:
                continue
            if document_asset_url(row["url"]) or document_asset_url(row["final_url"] or ""):
                continue
            source_id = row["source_id"]
            attempts[source_id] = max(attempts.get(source_id, 0), attempted)
        return attempts

    def recent_publication_channels(self, seed_urls: set[str], now: datetime) -> dict[str, int]:
        """Find public channels directly linked by seeds with verified recent articles."""
        start = now - timedelta(days=14)
        evidence = {}
        for seeds in batched(sorted(seed_urls), 500):
            marks = ",".join("?" for _ in seeds)
            rows = self._core.execute(
                f"""SELECT entry.source_url AS seed,home.final_url AS seed_target,channel.url,
                           unixepoch(channel.fetched_at) AS checked,article.url AS article_url
                    FROM links entry
                    CROSS JOIN pages home ON home.url=entry.source_url
                      AND home.source_id=entry.source_id
                    CROSS JOIN pages channel ON channel.url=entry.target_url
                      AND channel.source_id=entry.source_id
                    CROSS JOIN links post ON post.source_url=channel.url
                      AND post.source_id=channel.source_id
                    CROSS JOIN articles article ON article.url=post.target_url
                      AND article.source_id=channel.source_id
                    CROSS JOIN pages detail ON
                      detail.url=COALESCE(NULLIF(article.source_page_url,''),article.url)
                      AND detail.source_id=article.source_id
                    WHERE entry.source_url IN ({marks})
                      AND home.status=200 AND home.access_mode='public' AND NOT home.blocked_by_robots
                      AND channel.status=200 AND channel.access_mode='public'
                      AND NOT channel.blocked_by_robots AND channel.final_url=channel.url
                      AND channel.depth<=3 AND channel.page_kind IN ('news_listing','feed')
                      AND article.publication_type IN ('news','notice')
                      AND detail.status=200 AND detail.access_mode='public'
                      AND NOT detail.blocked_by_robots AND detail.final_url=article.url
                      AND detail.page_kind IN ('news_article','article')
                      AND unixepoch(post.discovered_at) BETWEEN ? AND ?
                      AND unixepoch(article.first_seen) BETWEEN ? AND ?
                      AND date(article.published_at,'+8 hours') BETWEEN ? AND ?
                      AND (length(article.published_at)=10 OR unixepoch(article.published_at)<=?)""",
                (
                    *seeds,
                    int(start.timestamp()),
                    int(now.timestamp()),
                    int(start.timestamp()),
                    int(now.timestamp()),
                    start.date().isoformat(),
                    now.date().isoformat(),
                    int(now.timestamp()),
                ),
            ).fetchall()
            for row in rows:
                url = row["url"]
                if (
                    url not in evidence
                    and row["checked"] is not None
                    and normalize_url(url) == url
                    and normalize_url(row["seed_target"] or "")
                    and normalize_url(row["article_url"]) == row["article_url"]
                    and not is_archive_listing(url)
                    and same_origin(url, row["seed"])
                    and same_origin(url, row["seed_target"] or "")
                    and same_origin(url, row["article_url"])
                ):
                    evidence[url] = row["checked"]
        return evidence

    def pending_public_documents(self, source_ids: set[str]) -> list[RowMapping]:
        """Find unfinished downloads that can justify another secondary visit."""
        if not source_ids:
            return []
        marks = ",".join("?" for _ in source_ids)
        return self._core.execute(
            f"""SELECT f.url,f.source_id,f.depth,unixepoch(f.discovered_at) AS queued_at,
                       previous.page_kind,previous.value_score,legacy.url AS legacy_url
                FROM frontier f
                LEFT JOIN pages previous ON previous.url=f.url
                LEFT JOIN assets current ON current.url=f.url
                LEFT JOIN assets legacy ON f.url LIKE 'https://%'
                    AND legacy.url='http:' || substr(f.url, 7)
                WHERE f.source_id IN ({marks}) AND f.status IN ('pending','processing')
                  AND current.url IS NULL
                  AND (previous.url IS NULL OR
                       (previous.access_mode IN ('public','unknown') AND NOT previous.blocked_by_robots
                        AND COALESCE(previous.error,'') NOT LIKE 'body exceeds %'))
                  AND EXISTS (
                    SELECT 1 FROM article_assets link JOIN articles a ON a.url=link.article_url
                    JOIN sources owner ON owner.id=a.source_id
                    LEFT JOIN pages article_page ON article_page.url=a.url
                    WHERE link.asset_url=f.url AND a.publication_type IN ('news','notice')
                      AND (a.document_link_count IS NULL OR a.document_link_count > 0)
                      AND owner.discovery_only=0
                      AND (article_page.url IS NULL OR article_page.access_mode='public')
                  )
                ORDER BY queued_at,f.url""",
            tuple(sorted(source_ids)),
        ).fetchall()

    def last_document_attempts(self, source_ids: set[str]) -> dict[str, int]:
        """Use completed frontier work to rotate sources with waiting downloads."""
        if not source_ids:
            return {}
        marks = ",".join("?" for _ in source_ids)
        rows = self._core.execute(
            f"""SELECT f.source_id,MAX(unixepoch(f.fetched_at)) AS attempted
                    FROM article_assets link JOIN frontier f ON f.url=link.asset_url
                    WHERE f.source_id IN ({marks}) AND f.status IN ('done','error')
                      AND unixepoch(f.fetched_at) IS NOT NULL
                    GROUP BY f.source_id""",
            tuple(sorted(source_ids)),
        ).fetchall()
        return {row["source_id"]: row["attempted"] for row in rows}

    def _restore_publication_listings(self, source_ids: set[str]) -> None:
        """Recover shallow public listings classified before link-based discovery."""
        placeholders = ",".join("?" for _ in source_ids)
        rows = self._core.execute(
            f"""SELECT url,score_reasons FROM pages
                WHERE source_id IN ({placeholders}) AND depth <= 3
                  AND status=200 AND access_mode='public'
                  AND (page_kind IN ('shell','page','navigation')
                    OR (page_kind='duplicate' AND NOT EXISTS (
                        SELECT 1 FROM articles a WHERE a.url=pages.url
                          OR a.url=pages.canonical_url OR a.url=pages.duplicate_of
                    )))""",
            tuple(sorted(source_ids)),
        ).fetchall()
        for chunk in batched(rows, 200):
            urls = [row["url"] for row in chunk]
            marks = ",".join("?" for _ in urls)
            links: dict[str, list[str]] = {url: [] for url in urls}
            for row in self._core.execute(
                f"SELECT source_url,target_url FROM links WHERE source_url IN ({marks})",
                tuple(urls),
            ):
                links[row["source_url"]].append(row["target_url"])
            updates = []
            for row in chunk:
                count = article_link_count(row["url"], links[row["url"]])
                if count < MIN_ARTICLE_LINK_SIGNAL:
                    continue
                try:
                    reasons = json.loads(row["score_reasons"] or "[]")
                except ValueError:
                    reasons = []
                if not isinstance(reasons, list):
                    reasons = []
                reasons.append(f"{count} same-host publication links; refresh as a listing")
                updates.append((json.dumps(reasons, ensure_ascii=False), row["url"]))
            if updates:
                self._core.executemany(
                    "UPDATE pages SET page_kind='news_listing',score_reasons=? WHERE url=?",
                    updates,
                )
                self._core.commit()

    def reset_seeds_and_listings(self, source_seeds: dict[str, set[str]]) -> int:
        """Re-enqueue seed URLs and news/course listing pages for incremental recrawl.

        Listing pages are the main source of newly published article links.  In
        incremental mode we revisit the shallow channel pages where new links
        appear, but do not replay every page of a deep historical archive.
        Article pages older than the source cutoff are still filtered during
        enqueue/process.
        """
        if not source_seeds:
            return 0
        source_ids = set(source_seeds)
        self._restore_publication_listings(source_ids)
        placeholders = ",".join("?" for _ in source_ids)
        params = tuple(sorted(source_ids))
        # A previously interrupted incremental run may have left thousands of
        # already-fetched archive pagination pages pending. Restore those deep
        # listings before resetting the current channel pages.
        self._core.execute(
            f"""UPDATE frontier SET status='done', last_error=NULL
                WHERE source_id IN ({placeholders})
                  AND status='pending'
                  AND depth > 3
                  AND url IN (
                      SELECT url FROM pages
                      WHERE source_id IN ({placeholders})
                        AND page_kind IN ('news_listing','course_resource','sitemap','feed')
                  )""",
            params + params,
        )
        # Reset shallow listing/channel pages. Depth three covers a seed ->
        # section -> listing -> first pagination-page traversal.
        self._core.execute(
            f"""UPDATE frontier SET status='pending'
                WHERE source_id IN ({placeholders})
                  AND status IN ('done','error','filtered')
                  AND url IN (
                      SELECT url FROM pages
                      WHERE source_id IN ({placeholders})
                        AND page_kind IN ('news_listing','course_resource','sitemap','feed')
                        AND depth <= 3
                  )""",
            params + params,
        )
        # Only currently configured seeds are reset. Historical depth-zero
        # seeds remain in the audit trail without retrying a permanently stale
        # endpoint on every incremental run.
        configured_seeds = [
            (source_id, seed)
            for source_id, seeds in sorted(source_seeds.items())
            for seed in sorted(seeds)
        ]
        if configured_seeds:
            self._core.executemany(
                """UPDATE frontier SET status='pending', depth=0, discovered_from=''
                   WHERE source_id=? AND url=?
                     AND status IN ('done','error','filtered','pending','processing')""",
                configured_seeds,
            )
        self._core.commit()
        return self._core.total_changes

    def pending(self, source_id: str | None = None, limit: int = 0) -> list[RowMapping]:
        clauses = ["status='pending'"]
        params: list[Any] = []
        if source_id:
            clauses.append("source_id=?")
            params.append(source_id)
        limit_sql = " LIMIT ?" if limit else ""
        if limit:
            params.append(limit)
        return self._core.execute(
            # Within a priority, visit seeds first, then untouched and least
            # recently fetched links so repeated small runs rotate listings.
            f"""SELECT frontier.*, EXISTS(
                    SELECT 1 FROM article_assets WHERE asset_url=frontier.url
                ) AS linked_document FROM frontier WHERE {" AND ".join(clauses)}
                ORDER BY priority DESC, depth=0 DESC, fetched_at, depth, discovered_at{limit_sql}""",
            params,
        ).fetchall()

    def verified_http_listing_twins(self, pending_urls: Iterable[str]) -> dict[str, bool]:
        """Return HTTP aliases with a verified HTTPS twin and prior-merge status.

        Matching is deliberately byte-for-byte after the scheme: both captures
        must be successful public current listings for the same source, with
        matching crawl context and a non-empty identical body digest. HTTP
        captures are rechecked after seven days so an old match cannot hide a
        later change on the HTTP endpoint.
        """
        candidates = sorted({url for url in pending_urls if url.startswith("http://")})
        duplicates: dict[str, bool] = {}
        for urls in batched(candidates, 500):
            marks = ",".join("?" for _ in urls)
            rows = self._core.execute(
                f"""SELECT p.url,pf.last_error
                    FROM pages p
                    JOIN pages q ON q.url='https:' || substr(p.url, 6)
                      AND q.source_id=p.source_id
                    JOIN frontier pf ON pf.url=p.url AND pf.source_id=p.source_id
                    JOIN frontier qf ON qf.url=q.url AND qf.source_id=q.source_id
                    WHERE p.url IN ({marks})
                      AND pf.status='pending' AND qf.status='pending'
                      AND (COALESCE(pf.last_error,'')=''
                        OR pf.last_error LIKE ?)
                      AND COALESCE(qf.last_error,'')=''
                      AND pf.depth=qf.depth AND p.depth=q.depth AND p.depth<=3
                      AND p.status=200 AND q.status=200
                      AND p.access_mode='public' AND q.access_mode='public'
                      AND NOT p.blocked_by_robots AND NOT q.blocked_by_robots
                      AND p.page_kind IN ('news_listing','feed')
                      AND q.page_kind IN ('news_listing','feed')
                      AND COALESCE(p.discovered_from,'')=COALESCE(q.discovered_from,'')
                      AND unixepoch(p.fetched_at) BETWEEN
                          unixepoch('now') - ? AND unixepoch('now')
                      AND p.sha256 IS NOT NULL AND p.sha256!='' AND p.sha256=q.sha256""",
                [*urls, f"{_HTTP_LISTING_TWIN_NOTE}%", _HTTP_LISTING_TWIN_RECHECK_SECONDS],
            )
            for row in rows:
                if not is_archive_listing(row["url"]):
                    duplicates[row["url"]] = str(row["last_error"] or "").startswith(
                        _HTTP_LISTING_TWIN_NOTE
                    )
        return duplicates

    def defer_verified_http_listing_twin(self, url: str, https_url: str) -> None:
        """Keep a verified protocol alias for recovery without spending a request."""
        self._core.execute(
            """UPDATE frontier SET status='filtered',last_error=?
               WHERE url=? AND status='pending'""",
            (_HTTP_LISTING_TWIN_NOTE + https_url, url),
        )
        self._core.commit()

    def mark_filtered(self, url: str, reason: str, *, processing: bool = False) -> None:
        self._core.execute(
            "UPDATE frontier SET status='filtered', last_error=?, fetched_at=? WHERE url=? AND status=?",
            (
                self._frontier_reason(url, reason),
                utc_now(),
                url,
                "processing" if processing else "pending",
            ),
        )
        self._core.commit()

    def filter_frontier(self, min_value_score: int = 16) -> dict[str, int]:
        """Batch-filter pending boilerplate and already-audited low-value URLs."""
        from .scoring import is_obvious_low_value_url

        rows = self._core.execute(
            "SELECT url,source_id,depth,discovered_from FROM frontier WHERE status='pending'"
        ).fetchall()
        filtered: list[tuple[str, str]] = []
        priority_updates: list[tuple[int, str]] = []
        for row in rows:
            url = row["url"]
            if not normalize_url(url):
                filtered.append(("malformed URL placeholder", url))
                continue
            low_value, reason = is_obvious_low_value_url(url)
            if low_value:
                filtered.append((reason, url))
                continue
            saved = self._core.execute(
                "SELECT value_score,page_kind FROM pages WHERE url=?", (url,)
            ).fetchone()
            if (
                int(row["depth"] or 0) > 0
                and saved
                and saved["page_kind"] not in {"error", "news_listing", "feed"}
                and int(saved["value_score"] or 0) < min_value_score
            ):
                filtered.append(
                    (
                        f"previous score {saved['value_score']} below crawl threshold ({saved['page_kind']})",
                        url,
                    )
                )
                continue
            priority_updates.append(
                (
                    url_priority(
                        url,
                        row["source_id"],
                        row["discovered_from"] or "",
                        page_kind=saved["page_kind"] if saved else "",
                    ),
                    url,
                )
            )
        if filtered:
            self._core.executemany(
                "UPDATE frontier SET status='filtered',last_error=?,fetched_at=? WHERE url=?",
                [(self._frontier_reason(url, reason), utc_now(), url) for reason, url in filtered],
            )
        if priority_updates:
            self._core.executemany("UPDATE frontier SET priority=? WHERE url=?", priority_updates)
        self._core.commit()
        return {
            "checked": len(rows),
            "filtered": len(filtered),
            "reprioritized": len(priority_updates),
        }

    def mark_processing(self, url: str) -> None:
        self._core.execute(
            "UPDATE frontier SET status='processing', attempts=attempts+1 WHERE url=?", (url,)
        )
        self._core.commit()

    def mark_done(self, url: str, error: str = "") -> None:
        last_error = self._frontier_reason(url, error) if error else ""
        self._core.execute(
            """UPDATE frontier SET status=?,
               last_error=CASE WHEN ? THEN ?
                 WHEN url LIKE 'http://%' AND last_error LIKE ? THEN last_error
                 ELSE '' END,
               fetched_at=? WHERE url=?""",
            (
                "error" if error else "done",
                bool(error),
                last_error,
                f"{_HTTP_LISTING_TWIN_NOTE}%",
                utc_now(),
                url,
            ),
        )
        self._core.commit()

    def save_page(
        self,
        page: PageDocument,
        source_id: str,
        depth: int,
        discovered_from: str = "",
        *,
        digest: str | None = None,
        duplicate_resolved: bool = False,
    ) -> Path | None:
        saved_page_kind = page.page_kind
        if (
            page.status == 0
            and not page.blocked_by_robots
            and _is_transient_fetch_error(page.error)
            and depth <= 3
        ):
            previous = self._core.execute(
                """SELECT source_id,status,access_mode,blocked_by_robots,page_kind,depth
                   FROM pages WHERE url=?""",
                (page.requested_url,),
            ).fetchone()
            if (
                previous
                and previous["source_id"] == source_id
                and previous["status"] == 200
                and previous["access_mode"] == "public"
                and not previous["blocked_by_robots"]
                and previous["depth"] <= 3
                and previous["page_kind"] in _CURRENT_LISTING_KINDS
            ):
                # Keep the last verified kind so the shallow listing reset can
                # grant this known listing one retry after a transport failure.
                # The current status, access mode, timestamp, and error below
                # still describe the failed fetch.
                saved_page_kind = previous["page_kind"]
        raw_path: Path | None = None
        if page.html:
            content = page.raw_body or page.html.encode("utf-8", errors="replace")
            if digest is None:
                digest = sha256_bytes(content)
            raw_path = self.data_dir / "pages" / f"{digest}.html"
            if not raw_path.exists():
                _atomic_write_bytes(raw_path, content)
            if not duplicate_resolved:
                duplicate = self.duplicate_page_url(
                    digest,
                    page.requested_url,
                    prefer_article=page.article is not None,
                )
                if duplicate and not page.duplicate_of:
                    page.duplicate_of = duplicate
        elif digest is None:
            digest = ""
        if page.status == 200 and page.html and page.article is None:
            old_urls = {page.requested_url, page.final_url, page.canonical_url}
            for old_url in filter(None, old_urls):
                self._core.execute("DELETE FROM article_media WHERE article_url=?", (old_url,))
                self._core.execute(
                    "UPDATE media SET article_url=NULL WHERE article_url=?", (old_url,)
                )
                self._core.execute("DELETE FROM articles WHERE url=?", (old_url,))
        self._core.execute(
            """INSERT INTO pages(url,source_id,final_url,status,content_type,fetched_at,depth,discovered_from,
               sha256,raw_path,title,canonical_url,error,blocked_by_robots,page_kind,access_mode,
               value_score,value_tier,score_reasons,published_at,duplicate_of)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(url) DO UPDATE SET final_url=excluded.final_url,status=excluded.status,
               content_type=excluded.content_type,fetched_at=excluded.fetched_at,depth=excluded.depth,
               discovered_from=excluded.discovered_from,sha256=excluded.sha256,raw_path=excluded.raw_path,
               title=excluded.title,canonical_url=excluded.canonical_url,error=excluded.error,
               blocked_by_robots=excluded.blocked_by_robots,page_kind=excluded.page_kind,
               access_mode=excluded.access_mode,value_score=excluded.value_score,
               value_tier=excluded.value_tier,score_reasons=excluded.score_reasons,
               published_at=CASE WHEN excluded.published_at IS NOT NULL AND excluded.published_at != ''
                            THEN excluded.published_at ELSE pages.published_at END,
               duplicate_of=excluded.duplicate_of""",
            (
                page.requested_url,
                source_id,
                page.final_url,
                page.status,
                page.content_type,
                page.fetched_at,
                depth,
                discovered_from,
                digest,
                str(raw_path) if raw_path else "",
                page.title,
                page.canonical_url,
                page.error,
                int(page.blocked_by_robots),
                saved_page_kind,
                page.access_mode,
                page.value_score,
                page.value_tier,
                json.dumps(page.score_reasons, ensure_ascii=False),
                page.published_at or (page.article.published_at if page.article else ""),
                page.duplicate_of,
            ),
        )
        self._core.commit()
        return raw_path

    def duplicate_page_url(
        self,
        digest: str,
        requested_url: str,
        *,
        prefer_article: bool,
    ) -> str:
        if not digest:
            return ""
        article_clause = (
            """AND EXISTS (
                   SELECT 1 FROM articles a
                   WHERE a.url=p.url
               )"""
            if prefer_article
            else ""
        )
        row = self._core.execute(
            f"""SELECT p.url FROM pages p WHERE p.sha256=? {article_clause}
                ORDER BY p.fetched_at,p.url LIMIT 1""",
            (digest,),
        ).fetchone()
        return str(row[0]) if row and row[0] != requested_url else ""

    def article_content_duplicate(
        self,
        source_id: str,
        content_hash: str,
        exclude_url: str,
    ) -> str:
        """Return the indexed article URL with the same body within a source."""

        if not content_hash:
            return ""
        row = self._core.execute(
            """SELECT url FROM articles
               WHERE source_id=? AND content_hash=? AND url != ?
               ORDER BY url LIMIT 1""",
            (source_id, content_hash, exclude_url),
        ).fetchone()
        return str(row[0]) if row else ""

    def save_asset(
        self,
        *,
        url: str,
        source_url: str,
        body: bytes,
        mime_type: str,
        access_mode: str = "public",
        value_score: int = 0,
        score_reasons: list[str] | None = None,
        error: str = "",
        refresh_publications: bool = False,
        backfill_fetched_at: str | None = None,
    ) -> Path | None:
        """Archive bytes and only replace an older public error when backfilling."""
        digest = sha256_bytes(body) if body else ""
        local_path: Path | None = None
        error = error or ("empty response body" if not body else "")
        error = error or document_download_error(url, body)
        status = "error" if error else "ok"
        if body and not error:
            mime_type = download_media_type(url, mime_type, body)
            extension = (
                mimetypes.guess_extension(mime_type.split(";", 1)[0])
                or Path(asset_path_for_suffix(urlsplit(url).path)).suffix.lower()
                or ".bin"
            )
            extension = extension if len(extension) <= 8 else ".bin"
            local_path = self.data_dir / "assets" / digest[:2] / f"{digest}{extension}"
            local_path.parent.mkdir(parents=True, exist_ok=True)
            if not local_path.exists():
                _atomic_write_bytes(local_path, body)
        result = self._core.execute(
            """INSERT INTO assets(url,source_url,local_path,mime_type,sha256,size,status,error,fetched_at,
               page_kind,access_mode,value_score,score_reasons)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(url) DO UPDATE SET source_url=excluded.source_url,
               local_path=excluded.local_path,mime_type=excluded.mime_type,sha256=excluded.sha256,
               size=excluded.size,status=excluded.status,error=excluded.error,fetched_at=excluded.fetched_at,
               page_kind=excluded.page_kind,access_mode=excluded.access_mode,value_score=excluded.value_score,
               score_reasons=excluded.score_reasons
               WHERE ? IS NULL OR (
                   assets.status='error' AND assets.access_mode='public'
                   AND excluded.status='ok' AND excluded.access_mode='public'
                   AND julianday(assets.fetched_at)<=julianday(?)
               )""",
            (
                url,
                source_url,
                str(local_path) if local_path else "",
                mime_type,
                digest,
                len(body),
                status,
                error,
                backfill_fetched_at or utc_now(),
                "document",
                access_mode,
                value_score,
                json.dumps(score_reasons or [], ensure_ascii=False),
                backfill_fetched_at,
                backfill_fetched_at,
            ),
        )
        if refresh_publications and result.rowcount:
            # The document and the work it creates must survive a restart together.
            self._core.execute(
                "UPDATE article_assets SET pending=? WHERE asset_url=?",
                (int(status == "ok" and access_mode == "public"), url),
            )
        self._core.commit()
        return local_path if result.rowcount else None

    def _save_prepared_asset_file(
        self,
        *,
        url: str,
        source_url: str,
        prepared: _PreparedAssetFile,
        access_mode: str,
        value_score: int,
        score_reasons: list[str] | None,
        refresh_publications: bool,
    ) -> Path | None:
        status = "error" if prepared.error else "ok"
        self._core.execute(
            """INSERT INTO assets(url,source_url,local_path,mime_type,sha256,size,status,error,fetched_at,
               page_kind,access_mode,value_score,score_reasons)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(url) DO UPDATE SET source_url=excluded.source_url,
               local_path=excluded.local_path,mime_type=excluded.mime_type,sha256=excluded.sha256,
               size=excluded.size,status=excluded.status,error=excluded.error,fetched_at=excluded.fetched_at,
               page_kind=excluded.page_kind,access_mode=excluded.access_mode,value_score=excluded.value_score,
               score_reasons=excluded.score_reasons""",
            (
                url,
                source_url,
                str(prepared.local_path) if prepared.local_path else "",
                prepared.mime_type,
                prepared.digest,
                prepared.size,
                status,
                prepared.error,
                utc_now(),
                "document",
                access_mode,
                value_score,
                json.dumps(score_reasons or [], ensure_ascii=False),
            ),
        )
        if refresh_publications:
            self._core.execute(
                "UPDATE article_assets SET pending=? WHERE asset_url=?",
                (int(status == "ok" and access_mode == "public"), url),
            )
        self._core.commit()
        return prepared.local_path

    def save_asset_file(
        self,
        *,
        url: str,
        source_url: str,
        body_path: str | Path,
        mime_type: str,
        access_mode: str = "public",
        value_score: int = 0,
        score_reasons: list[str] | None = None,
        refresh_publications: bool = False,
    ) -> Path | None:
        """Validate and atomically archive a downloaded object from disk."""

        prepared = _prepare_asset_file(self.data_dir, url, Path(body_path), mime_type)
        return self._save_prepared_asset_file(
            url=url,
            source_url=source_url,
            prepared=prepared,
            access_mode=access_mode,
            value_score=value_score,
            score_reasons=score_reasons,
            refresh_publications=refresh_publications,
        )

    async def save_asset_file_async(
        self,
        *,
        url: str,
        source_url: str,
        body_path: str | Path,
        mime_type: str,
        access_mode: str = "public",
        value_score: int = 0,
        score_reasons: list[str] | None = None,
        refresh_publications: bool = False,
    ) -> Path | None:
        """Keep disk hashing and archival off the crawler event loop."""

        task = asyncio.create_task(
            asyncio.to_thread(_prepare_asset_file, self.data_dir, url, Path(body_path), mime_type)
        )
        try:
            prepared = await asyncio.shield(task)
        except asyncio.CancelledError:
            # A worker thread cannot be cancelled. Finish its atomic archive and
            # persist the resulting record before propagating cancellation.
            prepared = await task
            self._save_prepared_asset_file(
                url=url,
                source_url=source_url,
                prepared=prepared,
                access_mode=access_mode,
                value_score=value_score,
                score_reasons=score_reasons,
                refresh_publications=refresh_publications,
            )
            raise
        return self._save_prepared_asset_file(
            url=url,
            source_url=source_url,
            prepared=prepared,
            access_mode=access_mode,
            value_score=value_score,
            score_reasons=score_reasons,
            refresh_publications=refresh_publications,
        )

    def linked_document(self, url: str) -> bool:
        return (
            self._core.execute(
                "SELECT 1 FROM article_assets WHERE asset_url=? LIMIT 1", (url,)
            ).fetchone()
            is not None
        )

    def linked_public_document(self, url: str, source_id: str) -> bool:
        """Require a public article owned by this source to link the document."""

        smile_form = is_smile_word_form(url)
        if smile_form and source_id != SMILE_SOURCE_ID:
            return False
        rows = self._core.execute(
            """SELECT CASE WHEN ? THEN article.body_html END AS body_html, article_page.url
                   FROM article_assets link
                   JOIN articles article ON article.url=link.article_url
                   JOIN sources owner ON owner.id=article.source_id
                   JOIN pages article_page
                     ON article_page.url=COALESCE(NULLIF(article.source_page_url,''),article.url)
                   WHERE link.asset_url=? AND article.source_id=?
                     AND owner.discovery_only=0
                     AND article_page.status=200
                     AND article_page.access_mode='public'
                     AND article_page.blocked_by_robots=0
                   LIMIT ?""",
            (smile_form, url, source_id, -1 if smile_form else 1),
        )
        if not smile_form:
            return rows.fetchone() is not None

        # Older link rows may have lost query strings or fragments during extraction.
        from .extract import smile_word_form_urls

        return any(url in smile_word_form_urls(row["body_html"] or "", row["url"]) for row in rows)

    def unseen_document_urls(self, urls: set[str]) -> set[str]:
        """Exclude every prior attempt, including blocked pages and legacy HTTP downloads."""
        candidates = {url: url for url in urls}
        for url in urls:
            if not url.startswith("https://"):
                continue
            legacy = "http:" + url[len("https:") :]
            if normalize_url(legacy) == url:
                candidates[legacy] = url
        unseen = urls.copy()
        with self.database.session_factory() as session:
            for chunk in batched(candidates, 300):
                known = (
                    select(Asset.url)
                    .where(Asset.url.in_(chunk))
                    .union_all(
                        select(Page.url).where(Page.url.in_(chunk)),
                        select(Frontier.url).where(Frontier.url.in_(chunk)),
                    )
                )
                unseen.difference_update(candidates[url] for url in session.scalars(known))
        return unseen

    def pending_article_assets(self, after_url: str = "", limit: int = 100) -> dict[str, set[str]]:
        """Page by owner so a single refresh includes all its completed downloads."""
        rows = self._core.execute(
            """SELECT article_url, asset_url FROM article_assets
               WHERE pending=1 AND article_url IN (
                   SELECT DISTINCT article_url FROM article_assets
                   WHERE pending=1 AND article_url>? ORDER BY article_url LIMIT ?
               )
               ORDER BY article_url""",
            (after_url, limit),
        ).fetchall()
        pending: dict[str, set[str]] = {}
        for row in rows:
            pending.setdefault(row["article_url"], set()).add(row["asset_url"])
        return pending

    def finish_article_assets(self, article_url: str) -> None:
        self._core.execute(
            "UPDATE article_assets SET pending=0 WHERE article_url=? AND pending=1", (article_url,)
        )
        self._core.commit()

    def update_page_score(self, url: str, score: Any) -> None:
        self._core.execute(
            """UPDATE pages SET page_kind=?,access_mode=?,value_score=?,value_tier=?,score_reasons=?,published_at=?
               WHERE url=?""",
            (
                score.page_kind,
                score.access_mode,
                score.value_score,
                score.value_tier,
                json.dumps(score.score_reasons, ensure_ascii=False),
                score.published_at,
                url,
            ),
        )
        self._core.commit()

    def save_links(self, source_url: str, source_id: str, links: Iterable[tuple[str, str]]) -> None:
        values = [(source_url, target, source_id, kind, utc_now()) for target, kind in links]
        if not values:
            return
        self._core.executemany(
            "INSERT OR IGNORE INTO links(source_url,target_url,source_id,kind,discovered_at) VALUES(?,?,?,?,?)",
            values,
        )
        self._core.commit()

    def save_article_hint(self, url: str, published_at: str, source_url: str) -> None:
        self._core.execute(
            """INSERT INTO article_hints(url,published_at,source_url,updated_at) VALUES(?,?,?,?)
               ON CONFLICT(url) DO UPDATE SET published_at=excluded.published_at,
               source_url=excluded.source_url,updated_at=excluded.updated_at""",
            (url, published_at, source_url, utc_now()),
        )
        self._core.commit()

    def article_hint(self, url: str) -> str:
        row = self._core.execute(
            "SELECT published_at FROM article_hints WHERE url=?", (url,)
        ).fetchone()
        return str(row[0]) if row and row[0] else ""

    def article_exists(self, url: str) -> bool:
        return (
            self._core.execute("SELECT 1 FROM articles WHERE url=?", (url,)).fetchone() is not None
        )

    def article_alias_exists(self, url: str) -> bool:
        return (
            self._core.execute(
                """SELECT 1
                   FROM pages p JOIN articles a
                     ON a.url=p.url OR a.url=p.final_url
                        OR a.url=p.canonical_url OR a.url=p.duplicate_of
                   WHERE p.url=? LIMIT 1""",
                (url,),
            ).fetchone()
            is not None
        )

    def needs_current_article_repair(self, url: str) -> bool:
        if self.article_exists(url) or self.article_alias_exists(url):
            return False
        page = self._core.execute(
            "SELECT access_mode,page_kind FROM pages WHERE url=?", (url,)
        ).fetchone()
        return page is None or (
            str(page["access_mode"] or "unknown") == "public"
            and str(page["page_kind"] or "unknown") in {"news_article", "article"}
        )

    def save_article(self, article: ArticleDocument, *, write_bundle: bool = True) -> str:
        # Reindexing can stage Core deletes before replacing the ORM row.  End
        # that Core transaction before the single pooled engine connection is
        # borrowed by the ORM session.
        self._core.commit()
        sanitize_article_document(article)
        content_hash = sha256_bytes(article.body_text.encode("utf-8", errors="replace"))
        now = utc_now()
        with self.database.session_factory.begin() as session:
            self._save_article_record(session, article, content_hash, now)
        if write_bundle:
            self.write_article_bundle(article, content_hash)
        return content_hash

    @staticmethod
    def _resolve_article_classifier(
        article: ArticleDocument,
        *,
        previous_type: str = "",
        previous_version: str = "",
    ) -> tuple[PublicationType, str]:
        publication_type = classify_publication(
            url=article.url,
            source_id=article.source_id,
            title=article.title,
            category=article.category,
            source_page_url=article.source_page_url,
        )
        classifier_version = classifier_version_for_type(
            publication_type,
            previous_type=previous_type,
            previous_version=previous_version,
        )
        return publication_type, classifier_version

    @staticmethod
    def _save_article_record(
        session: Session,
        article: ArticleDocument,
        content_hash: str,
        now: str,
        *,
        resolved_classifier: tuple[PublicationType, str] | None = None,
    ) -> Article:
        sanitize_article_document(article)
        raw_json = json.dumps(sanitize_json_value(article.raw_metadata), ensure_ascii=False)
        record = session.get(Article, article.url)
        previous_type = str(record.publication_type or "") if record is not None else ""
        previous_version = str(record.classifier_version or "") if record is not None else ""
        if resolved_classifier is None:
            resolved_classifier = Store._resolve_article_classifier(
                article,
                previous_type=previous_type,
                previous_version=previous_version,
            )
            article.publication_type, article.classifier_version = resolved_classifier
        publication_type, classifier_version = resolved_classifier
        if record is None:
            record = Article(
                url=article.url,
                source_id=article.source_id,
                first_seen=now,
                last_seen=now,
            )
            session.add(record)
        else:
            record.last_seen = now
        record.source_id = article.source_id
        record.title = article.title
        record.author = article.author
        record.published_at = article.published_at
        record.updated_at = article.updated_at
        record.category = article.category
        record.summary = article.summary
        record.body_html = article.body_html
        record.body_text = article.body_text
        record.body_markdown = article.body_markdown
        record.extraction_method = article.extraction_method
        record.source_page_url = article.source_page_url
        record.raw_json = raw_json
        # A local-only replacement invalidates the previous publication's registry.
        record.publication_images_json = None
        record.content_hash = content_hash
        record.publication_type = publication_type
        record.classifier_version = classifier_version
        return record

    def save_article_and_enqueue_for_sync(
        self,
        article: ArticleDocument,
        *,
        run_id: str | None = None,
        document_urls: set[str] | None = None,
        outbox: IngestionOutbox | None = None,
    ) -> str:
        """Snapshot spool objects and write the article/event in one UoW."""

        return self._save_article_with_sync_event(
            article, run_id=run_id, document_urls=document_urls, outbox=outbox
        )[0]

    def _save_article_with_sync_event(
        self,
        article: ArticleDocument,
        *,
        run_id: str | None = None,
        document_urls: set[str] | None = None,
        outbox: IngestionOutbox | None = None,
    ) -> tuple[str, bool]:
        """Return the content hash and whether this save added a publication event."""

        self._core.commit()
        sanitize_article_document(article)
        source = self.source_descriptor(article.source_id)
        if source.discovery_only:
            # Discovery sources still populate the local archive, but are not
            # publication ingestion inputs.
            return self.save_article(article), False
        content_hash = sha256_bytes(article.body_text.encode("utf-8", errors="replace"))
        # The version is part of the revision hash, so resolve it before spooling.
        # This is a primary-key lookup, not an archive-wide classifier scan.
        previous = self._core.execute(
            "SELECT publication_type,classifier_version FROM articles WHERE url=?",
            (article.url,),
        ).fetchone()
        resolved_classifier = self._resolve_article_classifier(
            article,
            previous_type=str(previous["publication_type"] or "") if previous else "",
            previous_version=str(previous["classifier_version"] or "") if previous else "",
        )
        article.publication_type, article.classifier_version = resolved_classifier
        if document_urls is None:
            asset_paths = self.asset_paths_for_article(
                article.url, article.source_page_url, require_complete=True
            )
        else:
            # A document may already have been fetched for another page.
            with self.database.session_factory() as session:
                downloaded = downloaded_documents(session, document_urls)
            asset_paths = self._asset_paths(downloaded, require_complete=True)
        outbox = outbox or IngestionOutbox(self.database)
        publication, local_objects = outbox.spool_article(
            article,
            self.data_dir,
            asset_paths=asset_paths,
        )
        self.write_article_bundle(article, content_hash)
        now = utc_now()
        with self.database.session_factory.begin() as session:
            record = self._save_article_record(
                session,
                article,
                content_hash,
                now,
                resolved_classifier=resolved_classifier,
            )
            record.publication_images_json = json.dumps(
                _image_records(article.images), ensure_ascii=False
            )
            if document_urls is not None:
                if record.document_link_count:
                    session.execute(
                        delete(ArticleAsset).where(ArticleAsset.article_url == article.url)
                    )
                record.document_link_count = len(document_urls)
                if document_urls:
                    session.flush()
                    session.add_all(
                        ArticleAsset(article_url=article.url, asset_url=url)
                        for url in sorted(document_urls)
                    )
            _, created = outbox.enqueue_publication_in_session_with_status(
                session,
                publication,
                source=source,
                local_objects=local_objects,
                run_id=run_id,
                asset_archive=self.data_dir,
            )
        return content_hash, created

    def enqueue_article_for_sync(
        self,
        article: ArticleDocument,
        *,
        run_id: str | None = None,
    ) -> str | None:
        """Snapshot an article and its local objects into the durable outbox."""

        sanitize_article_document(article)
        source = self.source_descriptor(article.source_id)
        if source.discovery_only:
            return None
        asset_paths = self.asset_paths_for_article(
            article.url, article.source_page_url, require_complete=True
        )
        return IngestionOutbox(self.database).enqueue_article(
            article,
            self.data_dir,
            source=source,
            asset_paths=asset_paths,
            run_id=run_id,
        )

    def media_paths_for_article(self, article_url: str) -> dict[str, tuple[str, str]]:
        with self.database.session_factory() as session:
            # ``media.article_url`` identifies the page that first downloaded
            # an object, while ``article_media`` records every article that
            # references it.  Shared media can therefore have a NULL owner
            # URL and still be a valid object for this article.
            rows = session.scalars(
                select(Media)
                .outerjoin(ArticleMedia, ArticleMedia.image_url == Media.url)
                .where(
                    or_(
                        Media.article_url == article_url,
                        ArticleMedia.article_url == article_url,
                    )
                )
                .order_by(Media.url)
            ).all()
            return {
                str(row.url): (
                    str(path),
                    str(row.mime_type or "application/octet-stream"),
                )
                for row in rows
                if (path := archive_file(self.data_dir, row.local_path, "media"))
            }

    def asset_paths_for_article(
        self,
        article_url: str,
        source_page_url: str = "",
        *,
        require_complete: bool = False,
    ) -> dict[str, tuple[str, str]]:
        """Return only downloaded linked assets for one article snapshot."""

        if not article_url and not source_page_url:
            return {}
        with self.database.session_factory() as session:
            tracked = session.scalar(
                select(Article.document_link_count).where(Article.url == article_url)
            )
            rows = article_assets(session, article_url, source_page_url, tracked)
        return self._asset_paths(rows, require_complete=require_complete)

    def _asset_paths(
        self, rows: list[PublicAsset], *, require_complete: bool = False
    ) -> dict[str, tuple[str, str]]:
        paths = {
            row.url: (str(path), row.mime_type or "application/octet-stream")
            for row in rows
            if (path := archive_file(self.data_dir, row.local_path, "assets"))
        }
        if require_complete and len(paths) != len(rows):
            raise FileNotFoundError("downloaded attachment missing from archive")
        return paths

    def sync_article_page(
        self,
        after_url: str = "",
        limit: int = 100,
        source_ids: set[str] | None = None,
    ) -> list[ArticleDocument]:
        """Read a bounded source-filtered keyset page for sync backfill."""

        return [
            snapshot.article
            for snapshot in self.sync_article_snapshot_page(
                after_url,
                limit,
                source_ids,
            )
        ]

    def sync_article_snapshot_page(
        self,
        after_url: str = "",
        limit: int = 100,
        source_ids: set[str] | None = None,
        *,
        article_urls: set[str] | None = None,
    ) -> list[ArticleSyncSnapshot]:
        """Read articles and linked local objects with bounded bulk queries.

        The article URL is the keyset cursor.  Every relationship query is
        scoped to this page, so a backfill does not grow its query count with
        the number of articles in a chunk.  Files are checked only after the
        read-only database session closes; callers may therefore spool and
        hash objects without holding a database transaction.
        """

        if limit < 1:
            raise ValueError("sync backfill limit must be positive")
        with self.database.session_factory() as session:
            query = select(Article)
            if article_urls is not None:
                query = query.where(Article.url.in_(article_urls))
            if source_ids:
                query = query.where(Article.source_id.in_(sorted(source_ids)))
            if after_url:
                query = query.where(Article.url > after_url)
            query = query.order_by(Article.url).limit(limit)
            rows = session.scalars(query).all()
            if not rows:
                return []

            legacy_urls = {
                url
                for row in rows
                if row.document_link_count is None
                for url in (row.url, row.source_page_url)
                if url
            }
            tracked_urls = {row.url for row in rows if row.document_link_count}
            assets_by_source = public_article_assets(session, legacy_urls, tracked_urls)
            article_values = [
                {
                    "url": row.url,
                    "source_id": row.source_id,
                    "title": row.title or "",
                    "author": row.author or "",
                    "published_at": row.published_at or "",
                    "updated_at": row.updated_at or "",
                    "category": row.category or "",
                    "summary": row.summary or "",
                    "body_html": row.body_html or "",
                    "body_text": row.body_text or "",
                    "body_markdown": row.body_markdown or "",
                    "extraction_method": row.extraction_method or "",
                    "source_page_url": row.source_page_url or row.url,
                    "document_link_count": row.document_link_count,
                    "publication_images_json": row.publication_images_json,
                    "raw_json": row.raw_json,
                    "publication_type": row.publication_type,
                    "classifier_version": row.classifier_version,
                }
                for row in rows
            ]

        # Resolve files only after releasing the database connection.
        result: list[ArticleSyncSnapshot] = []
        for values in article_values:
            article_url = str(values["url"])
            source_page_url = str(values["source_page_url"])
            raw_metadata: dict[str, Any] = {}
            if values["raw_json"]:
                try:
                    value = json.loads(values["raw_json"])
                    if isinstance(value, dict):
                        raw_metadata = value
                except (TypeError, ValueError):
                    pass
            article = ArticleDocument(
                url=article_url,
                source_id=str(values["source_id"]),
                title=str(values["title"]),
                author=str(values["author"]),
                published_at=str(values["published_at"]),
                updated_at=str(values["updated_at"]),
                category=str(values["category"]),
                summary=str(values["summary"]),
                body_html=str(values["body_html"]),
                body_text=str(values["body_text"]),
                body_markdown=str(values["body_markdown"]),
                extraction_method=str(values["extraction_method"]),
                source_page_url=source_page_url,
                raw_metadata=raw_metadata,
                images=_article_image_refs(
                    self.data_dir,
                    article_url,
                    str(values["body_html"]),
                    source_page_url,
                    values["publication_images_json"],
                ),
                publication_type=values["publication_type"],
                classifier_version=values["classifier_version"],
            )
            tracked = values["document_link_count"] is not None
            owners = (article_url,) if tracked else dict.fromkeys((article_url, source_page_url))
            assets = [asset for url in owners for asset in assets_by_source.get((tracked, url), ())]
            asset_paths = self._asset_paths(assets)

            result.append(
                ArticleSyncSnapshot(
                    article=article,
                    asset_paths=asset_paths,
                    missing_assets=len(asset_paths) != len(assets),
                    has_image_registry=values["publication_images_json"] is not None,
                )
            )
        return result

    def rebuild_markdown(
        self,
        source_ids: set[str] | None = None,
        *,
        after_url: str = "",
        limit: int = 0,
        chunk_size: int = 100,
        progress: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        """Rebuild article Markdown from archived body HTML and enqueue it.

        This repair deliberately reads article rows and their archived bundle
        metadata instead of reparsing saved pages.  The article URL is the
        keyset cursor, and only ``body_markdown`` plus bundle image metadata
        are rewritten; the stored source HTML and all other article fields
        remain unchanged.
        """

        if chunk_size < 1 or chunk_size > 1_000:
            raise ValueError("Markdown rebuild chunk size must be between 1 and 1000")
        if limit < 0:
            raise ValueError("Markdown rebuild limit must not be negative")
        scanned = 0
        changed = 0
        enqueued = 0
        errors = 0
        cursor = after_url
        remaining = limit
        outbox = IngestionOutbox(self.database)
        while True:
            page_limit = min(chunk_size, remaining) if remaining else chunk_size
            snapshots = self.sync_article_snapshot_page(cursor, page_limit, source_ids)
            if not snapshots:
                break
            # Keep discovery policy current between pages, even during a long repair.
            source_for_page = cache(self.source_descriptor)
            for snapshot in snapshots:
                article = snapshot.article
                cursor = article.url
                scanned += 1
                try:
                    images = article.images
                    if snapshot.has_image_registry:
                        images = _body_image_refs(
                            article.url, article.body_html, article.source_page_url, article.images
                        )
                    image_sources = {
                        image_source_hash(image.url): image.url for image in images if image.url
                    }
                    body_markdown = html_to_markdown(
                        article.body_html,
                        base_url=article.source_page_url or article.url,
                        image_sources=image_sources,
                        strict_image_sources=True,
                    )
                    if body_markdown != article.body_markdown or images != article.images:
                        self._core.execute(
                            "UPDATE articles SET body_markdown=?, publication_images_json=? WHERE url=?",
                            (
                                body_markdown,
                                json.dumps(_image_records(images), ensure_ascii=False),
                                article.url,
                            ),
                        )
                        self._core.commit()
                        changed += int(body_markdown != article.body_markdown)
                    article.images = images
                    article.body_markdown = body_markdown
                    self.write_article_bundle(article)
                    # Release the single pooled SQLite connection before ORM reads.
                    self._core.commit()
                    source = source_for_page(article.source_id)
                    if source.discovery_only:
                        continue
                    _, created = outbox.enqueue_article_with_status(
                        article,
                        self.data_dir,
                        source=source,
                        asset_paths=snapshot.assets_for_sync(),
                    )
                    enqueued += int(created)
                except (OSError, ValueError, KeyError) as exc:
                    errors += 1
                    if progress is not None:
                        progress({"url": article.url, "error": type(exc).__name__})
            if progress is not None:
                progress(
                    {
                        "scanned": scanned,
                        "last_url": cursor,
                        "changed": changed,
                        "enqueued": enqueued,
                        "errors": errors,
                    }
                )
            if remaining:
                remaining -= len(snapshots)
                if remaining <= 0:
                    break
        return {
            "scanned": scanned,
            "last_url": cursor,
            "changed": changed,
            "enqueued": enqueued,
            "errors": errors,
        }

    def write_article_bundle(
        self, article: ArticleDocument, content_hash: str | None = None
    ) -> None:
        sanitize_article_document(article)
        content_hash = content_hash or sha256_bytes(
            article.body_text.encode("utf-8", errors="replace")
        )
        archive_key = article_bundle_key(article.url)
        base = self.data_dir / "articles" / archive_key
        payload = {
            "archive_key": archive_key,
            "content_hash": content_hash,
            "url": article.url,
            "source_id": article.source_id,
            "title": article.title,
            "author": article.author,
            "published_at": article.published_at,
            "updated_at": article.updated_at,
            "category": article.category,
            "summary": article.summary,
            "body_text": article.body_text,
            "body_markdown": article.body_markdown,
            "extraction_method": article.extraction_method,
            "source_page_url": article.source_page_url,
            "raw_metadata": article.raw_metadata,
            "images": _image_records(article.images),
        }
        _write_bundle_bytes(
            base.with_suffix(".json"),
            json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8"),
        )
        _write_bundle_bytes(base.with_suffix(".html"), article.body_html.encode("utf-8"))

    def rebuild_article_bundles(self) -> dict[str, int]:
        """Rebuild every URL-specific JSON/HTML article archive from SQLite."""
        rebuilt = 0
        for row in self._core.execute("SELECT * FROM articles ORDER BY url"):
            try:
                raw_metadata = json.loads(row["raw_json"] or "{}")
            except json.JSONDecodeError:
                raw_metadata = {}
            article_url = str(row["url"])
            article = ArticleDocument(
                url=article_url,
                source_id=str(row["source_id"]),
                title=str(row["title"] or ""),
                author=str(row["author"] or ""),
                published_at=str(row["published_at"] or ""),
                updated_at=str(row["updated_at"] or ""),
                category=str(row["category"] or ""),
                summary=str(row["summary"] or ""),
                body_html=str(row["body_html"] or ""),
                body_text=str(row["body_text"] or ""),
                body_markdown=str(row["body_markdown"] or ""),
                extraction_method=str(row["extraction_method"] or ""),
                source_page_url=str(row["source_page_url"] or ""),
                raw_metadata=raw_metadata if isinstance(raw_metadata, dict) else {},
                images=_article_image_refs(
                    self.data_dir,
                    article_url,
                    str(row["body_html"] or ""),
                    str(row["source_page_url"] or article_url),
                    row["publication_images_json"],
                ),
            )
            self.write_article_bundle(article, str(row["content_hash"] or ""))
            rebuilt += 1
        return {"rebuilt": rebuilt}

    def save_media(
        self,
        image: ImageRef,
        body: bytes,
        content_type: str,
        article_url: str,
        source_page_url: str,
        error: str = "",
    ) -> Path | None:
        digest = sha256_bytes(body) if body else ""
        local_path: Path | None = None
        status = "error" if error else "ok"
        if body and not error:
            extension = (
                mimetypes.guess_extension(content_type.split(";", 1)[0])
                or Path(urlsplit(image.url).path).suffix.lower()
                or ".bin"
            )
            extension = extension if len(extension) <= 8 else ".bin"
            local_path = self.data_dir / "media" / digest[:2] / f"{digest}{extension}"
            local_path.parent.mkdir(parents=True, exist_ok=True)
            if not local_path.exists():
                _atomic_write_bytes(local_path, body)
        self._core.execute(
            """INSERT INTO media(url,article_url,source_page_url,local_path,mime_type,sha256,size,alt,title,caption,status,error,fetched_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(url) DO UPDATE SET article_url=excluded.article_url,source_page_url=excluded.source_page_url,
               local_path=CASE WHEN excluded.local_path != '' THEN excluded.local_path ELSE media.local_path END,
               mime_type=CASE WHEN excluded.status != 'error' THEN excluded.mime_type ELSE media.mime_type END,
               sha256=CASE WHEN excluded.sha256 != '' THEN excluded.sha256 ELSE media.sha256 END,
               size=CASE WHEN excluded.status != 'error' THEN excluded.size ELSE media.size END,
               alt=excluded.alt,title=excluded.title,caption=excluded.caption,
               status=CASE WHEN media.status='ok' AND excluded.status='error' THEN media.status ELSE excluded.status END,
               error=CASE WHEN media.status='ok' AND excluded.status='error' THEN media.error ELSE excluded.error END,
               fetched_at=excluded.fetched_at""",
            (
                image.url,
                article_url,
                source_page_url,
                str(local_path) if local_path else "",
                content_type,
                digest,
                len(body),
                image.alt,
                image.title,
                image.caption,
                status,
                error,
                utc_now(),
            ),
        )
        self._core.execute(
            """INSERT INTO article_media(article_url,image_url,local_path,alt,title,caption,created_at)
               VALUES(?,?,?,?,?,?,?) ON CONFLICT(article_url,image_url) DO UPDATE SET
               local_path=CASE WHEN excluded.local_path != '' THEN excluded.local_path
                          ELSE article_media.local_path END,
               alt=excluded.alt,title=excluded.title,
               caption=excluded.caption""",
            (
                article_url,
                image.url,
                str(local_path) if local_path else "",
                image.alt,
                image.title,
                image.caption,
                utc_now(),
            ),
        )
        self._core.commit()
        return local_path

    def link_media(self, image: ImageRef, article_url: str, source_page_url: str = "") -> None:
        """Attach an already stored media URL to another article reference."""
        row = self._core.execute(
            "SELECT local_path FROM media WHERE url=?", (image.url,)
        ).fetchone()
        if not row:
            return
        self._core.execute(
            """INSERT INTO article_media(article_url,image_url,local_path,alt,title,caption,created_at)
               VALUES(?,?,?,?,?,?,?) ON CONFLICT(article_url,image_url) DO UPDATE SET
               local_path=excluded.local_path,alt=excluded.alt,title=excluded.title,
               caption=excluded.caption""",
            (
                article_url,
                image.url,
                row["local_path"] or "",
                image.alt,
                image.title,
                image.caption,
                utc_now(),
            ),
        )
        self._core.commit()

    def _blocked_host_article_urls(
        self, source_id: str | None = None
    ) -> list[tuple[str, str, str]]:
        """Return (url, source_id, blocked_host) for articles on blocked hosts."""
        params: list[str] = []
        where = ""
        if source_id:
            where = "WHERE id=?"
            params.append(source_id)
        rows = self._core.execute(
            f"SELECT id, blocked_hosts FROM sources {where}", params
        ).fetchall()
        results: list[tuple[str, str, str]] = []
        for source_row in rows:
            sid = str(source_row["id"])
            blocked = json.loads(source_row["blocked_hosts"] or "[]")
            if not blocked:
                continue
            article_rows = self._core.execute(
                "SELECT url FROM articles WHERE source_id=?", (sid,)
            ).fetchall()
            for article_row in article_rows:
                url = str(article_row["url"])
                if host_matches(url, blocked):
                    host = (urlsplit(url).hostname or "").lower()
                    for bh in blocked:
                        if host == bh.lower() or host.endswith("." + bh.lower()):
                            results.append((url, sid, bh))
                            break
        return results

    def cleanup_blocked_host_articles(
        self, source_id: str | None = None, commit: bool = False
    ) -> dict[str, Any]:
        """Remove articles whose URL host is blocked for their source.

        Blocked hosts are third-party services/mirrors that were discovered from
        a source but should not have been indexed as articles. The media files
        themselves are kept; only the database links are cleared.
        """
        candidates = self._blocked_host_article_urls(source_id)
        removed = 0
        urls = {url for url, _, _ in candidates}
        if commit and urls:
            for url in urls:
                self._core.execute("DELETE FROM article_media WHERE article_url=?", (url,))
                self._core.execute("UPDATE media SET article_url=NULL WHERE article_url=?", (url,))
                removed += self._core.execute("DELETE FROM articles WHERE url=?", (url,)).rowcount
            self._core.commit()
        return {
            "candidate_urls": len(urls),
            "removed_articles": removed if commit else 0,
            "dry_run": not commit,
        }

    def _orphan_media_rows(self) -> list[RowMapping]:
        """Return media rows with no article_media relationship."""
        return self._core.execute(
            """SELECT m.url, m.article_url, m.local_path, m.status
               FROM media m
               LEFT JOIN article_media am ON am.image_url=m.url
               WHERE am.image_url IS NULL"""
        ).fetchall()

    def _relink_orphan_media(self, rows: list[RowMapping]) -> tuple[int, int]:
        """Try to reconnect orphan media rows to their article bundles.

        Returns (relinked_count, dangling_count) where dangling means the
        media.article_url points to a missing article.
        """
        relinked = 0
        dangling = 0
        for row in rows:
            article_url = row["article_url"] or ""
            if not article_url:
                continue
            article_row = self._core.execute(
                "SELECT 1 FROM articles WHERE url=?", (article_url,)
            ).fetchone()
            if not article_row:
                dangling += 1
                self._core.execute("UPDATE media SET article_url=NULL WHERE url=?", (row["url"],))
                continue
            bundle = article_bundle_path(self.data_dir, article_url)
            if not bundle.exists():
                continue
            try:
                payload = json.loads(bundle.read_text(encoding="utf-8"))
            except (OSError, UnicodeError, json.JSONDecodeError):
                continue
            images = payload.get("images", []) if isinstance(payload, dict) else []
            for value in images:
                if not isinstance(value, dict):
                    continue
                if str(value.get("url") or "") != row["url"]:
                    continue
                self.link_media(
                    ImageRef(
                        url=row["url"],
                        alt=str(value.get("alt") or ""),
                        title=str(value.get("title") or ""),
                        caption=str(value.get("caption") or ""),
                        article_url=article_url,
                    ),
                    article_url,
                    "",
                )
                relinked += 1
                break
        return relinked, dangling

    def _orphan_media_breakdown(self, rows: list[RowMapping]) -> dict[str, int]:
        """Categorize orphan media rows for reporting.

        - stale_linkage: article_url points to an existing article but the
          article_media row is missing.
        - dangling_linkage: article_url points to a removed article.
        - unreferenced: article_url is NULL, so the media was never linked.
        """
        stale = 0
        dangling = 0
        unreferenced = 0
        article_urls = {row["article_url"] for row in rows if row["article_url"]}
        existing: set[str] = set()
        if article_urls:
            placeholders = ",".join("?" for _ in article_urls)
            existing = {
                str(r[0])
                for r in self._core.execute(
                    f"SELECT url FROM articles WHERE url IN ({placeholders})",
                    tuple(article_urls),
                ).fetchall()
            }
        for row in rows:
            article_url = row["article_url"] or ""
            if not article_url:
                unreferenced += 1
            elif article_url in existing:
                stale += 1
            else:
                dangling += 1
        return {
            "stale_linkage": stale,
            "dangling_linkage": dangling,
            "unreferenced": unreferenced,
        }

    def cleanup_orphan_media(self, commit: bool = False) -> dict[str, Any]:
        """Repair or remove media rows that are not linked to any article.

        Orphans usually come from deleted articles or pre-relationship media.
        First we try to relink media whose article_url still points to a saved
        article bundle. Remaining unlinked rows are then removed from the media
        table; actual files on disk are left in place so the cleanup is safe to
        reverse by re-running image downloads.
        """
        rows = self._orphan_media_rows()
        breakdown = self._orphan_media_breakdown(rows)
        relinked = 0
        dangling = 0
        deleted = 0
        if commit and rows:
            relinked, dangling = self._relink_orphan_media(rows)
            # After relinking, any row still without article_media is unreferenced.
            still_orphan = self._orphan_media_rows()
            for row in still_orphan:
                self._core.execute("DELETE FROM media WHERE url=?", (row["url"],))
                deleted += 1
            self._core.commit()
        return {
            "orphan_media": len(rows),
            **breakdown,
            "relinked": relinked if commit else 0,
            "dangling_cleared": dangling if commit else 0,
            "deleted": deleted if commit else 0,
            "dry_run": not commit,
        }

    def reassign_articles_by_host(
        self, source_id: str | None = None, commit: bool = False
    ) -> dict[str, Any]:
        """Reassign articles to the source whose allowed_hosts match their URL host.

        Articles whose host does not match any configured source are removed,
        because they were either discovered through a redirect or stored before
        the host allowlist was enforced.
        """
        host_to_source: dict[str, str] = {}
        for row in self._core.execute("SELECT id, allowed_hosts FROM sources"):
            sid = str(row["id"])
            for host in json.loads(row["allowed_hosts"] or "[]"):
                host_to_source[str(host).lower().lstrip("*.")] = sid

        params: list[str] = []
        where = ""
        if source_id:
            where = "WHERE source_id=?"
            params.append(source_id)
        rows = self._core.execute(
            f"SELECT url, source_id FROM articles {where}", tuple(params)
        ).fetchall()

        reassigned = 0
        deleted = 0
        for row in rows:
            url = str(row["url"])
            current = str(row["source_id"])
            host = (urlsplit(url).hostname or "").lower()
            matched = None
            for allowed, sid in host_to_source.items():
                if host == allowed or host.endswith("." + allowed):
                    matched = sid
                    break
            if matched and matched != current:
                if commit:
                    self._core.execute(
                        "UPDATE articles SET source_id=? WHERE url=?", (matched, url)
                    )
                reassigned += 1
            elif not matched:
                if commit:
                    self._core.execute("DELETE FROM article_media WHERE article_url=?", (url,))
                    self._core.execute(
                        "UPDATE media SET article_url=NULL WHERE article_url=?", (url,)
                    )
                    deleted += self._core.execute(
                        "DELETE FROM articles WHERE url=?", (url,)
                    ).rowcount
                else:
                    deleted += 1
        if commit and (reassigned or deleted):
            self._core.commit()
        return {
            "scanned": len(rows),
            "reassigned": reassigned,
            "deleted": deleted,
            "dry_run": not commit,
        }

    def trim_excess_images(
        self,
        source_caps: dict[str, int] | None = None,
        commit: bool = False,
    ) -> dict[str, Any]:
        """Remove article-media relationships that exceed per-source caps.

        Crawl-time image caps prevent new articles from downloading too many
        images, but historical crawls may still have more relationships. This
        pass deletes the excess relationships so that ``cleanup_orphan_media``
        can remove the now-unreferenced media rows.
        """
        deleted = 0
        if not source_caps:
            return {"deleted": 0, "dry_run": not commit}
        for sid, cap in source_caps.items():
            if cap <= 0:
                continue
            rows = self._core.execute(
                """
                SELECT a.url AS article_url, a.content_hash
                FROM articles a
                JOIN article_media am ON am.article_url=a.url
                WHERE a.source_id=?
                GROUP BY a.url
                HAVING COUNT(am.image_url) > ?
                """,
                (sid, cap),
            ).fetchall()
            for row in rows:
                article_url = row["article_url"]
                # Keep the first ``cap`` rows ordered by creation time; this
                # mirrors the original extraction order.
                to_delete = self._core.execute(
                    """
                    SELECT image_url FROM article_media
                    WHERE article_url=?
                    ORDER BY created_at, image_url
                    LIMIT -1 OFFSET ?
                    """,
                    (article_url, cap),
                ).fetchall()
                removed_urls = {str(del_row["image_url"]) for del_row in to_delete}
                for del_row in to_delete:
                    if commit:
                        self._core.execute(
                            "DELETE FROM article_media WHERE article_url=? AND image_url=?",
                            (article_url, del_row["image_url"]),
                        )
                        self._core.execute(
                            "UPDATE media SET article_url=NULL WHERE url=? AND article_url=?",
                            (del_row["image_url"], article_url),
                        )
                    deleted += 1
                if commit and removed_urls:
                    bundle = article_bundle_path(self.data_dir, article_url)
                    if bundle.exists():
                        try:
                            payload = json.loads(bundle.read_text(encoding="utf-8"))
                        except (OSError, UnicodeError, json.JSONDecodeError):
                            payload = None
                        if isinstance(payload, dict) and payload.get("url") == article_url:
                            images = payload.get("images")
                            if isinstance(images, list):
                                payload["images"] = [
                                    image
                                    for image in images
                                    if not isinstance(image, dict)
                                    or str(image.get("url") or "") not in removed_urls
                                ]
                                bundle.write_text(
                                    json.dumps(payload, ensure_ascii=False, indent=2),
                                    encoding="utf-8",
                                )
        if commit and deleted:
            self._core.commit()
        return {"deleted": deleted, "dry_run": not commit}

    def cleanup_data(
        self,
        source_id: str | None = None,
        commit: bool = False,
        source_caps: dict[str, int] | None = None,
    ) -> dict[str, Any]:
        """Run cleanup passes for blocked-host articles, orphan media, and excess images."""
        return {
            "blocked_host_articles": self.cleanup_blocked_host_articles(source_id, commit),
            "misassigned_host_articles": self.reassign_articles_by_host(source_id, commit),
            "excess_images": self.trim_excess_images(source_caps, commit),
            "orphan_media": self.cleanup_orphan_media(commit),
            "commit": commit,
        }

    def failure(self, url: str, source_id: str, error: str, status: int | None = None) -> None:
        # One row per URL keeps the table bounded on hosts with persistent
        # failures; attempts still records how often the URL has failed.
        self._core.execute(
            """INSERT INTO failures(url,source_id,error,status,last_seen) VALUES(?,?,?,?,?)
               ON CONFLICT(url) DO UPDATE SET source_id=excluded.source_id,
               error=excluded.error,status=excluded.status,
               attempts=failures.attempts+1,last_seen=excluded.last_seen""",
            (url, source_id, error, status, utc_now()),
        )
        self._core.commit()

    def stats(self) -> dict[str, int]:
        names = {
            "sources": "sources",
            "frontier": "frontier",
            "pages": "pages",
            "articles": "articles",
            "media": "media",
            "assets": "assets",
            "article_media": "article_media",
            "failures": "failures",
        }
        result = {
            name: int(self._core.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
            for name, table in names.items()
        }
        result["frontier_filtered"] = int(
            self._core.execute("SELECT COUNT(*) FROM frontier WHERE status='filtered'").fetchone()[
                0
            ]
        )
        result["pages_indexable"] = int(
            self._core.execute("SELECT COUNT(*) FROM pages WHERE value_score >= 16").fetchone()[0]
        )
        return result

    def export_jsonl(self, output: str | Path) -> Path:
        target = Path(output)
        target.parent.mkdir(parents=True, exist_ok=True)
        rows = self._core.execute(
            "SELECT * FROM articles ORDER BY published_at DESC, url"
        ).fetchall()
        images_by_article: dict[str, list[dict[str, Any]]] = {}
        urls = [str(row["url"]) for row in rows]
        for offset in range(0, len(urls), 500):
            chunk = urls[offset : offset + 500]
            placeholders = ",".join("?" for _ in chunk)
            for image in self._core.execute(
                f"""SELECT article_url,image_url AS url,local_path,alt,title,caption
                    FROM article_media WHERE article_url IN ({placeholders})
                    ORDER BY article_url,image_url""",
                chunk,
            ).fetchall():
                images_by_article.setdefault(str(image["article_url"]), []).append(
                    {
                        "url": image["url"],
                        "local_path": image["local_path"],
                        "alt": image["alt"],
                        "title": image["title"],
                        "caption": image["caption"],
                    }
                )
        with target.open("w", encoding="utf-8") as handle:
            for row in rows:
                item = dict(row)
                item["images"] = images_by_article.get(str(row["url"]), [])
                handle.write(json.dumps(item, ensure_ascii=False) + "\n")
        return target

    def source_newest_dates(self, source_ids: set[str]) -> dict[str, datetime]:
        """Return the newest article date per source, used for incremental crawls.

        Only sources that already have dated articles get a cutoff; sources with
        no previous articles are crawled without a date restriction.
        """
        if not source_ids:
            return {}
        result: dict[str, datetime] = {}
        now = datetime.now().astimezone()
        for source_id in sorted(source_ids):
            # Published timestamps are ISO strings with mixed UTC offsets, so
            # a textual MAX() picks the wrong row.  Sample the most recently
            # seen articles and compare parsed aware datetimes instead.
            rows = self._core.execute(
                """SELECT published_at FROM articles
                   WHERE source_id=? AND published_at IS NOT NULL AND published_at != ''
                   ORDER BY last_seen DESC LIMIT 50""",
                (source_id,),
            ).fetchall()
            newest: datetime | None = None
            for row in rows:
                value = str(row["published_at"])
                try:
                    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
                except ValueError:
                    continue
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=now.tzinfo)
                # Future-dated articles (parsing artifacts or scheduled posts)
                # must not push the incremental cutoff past now, or we would
                # skip current content that should be refreshed.
                if parsed > now:
                    parsed = now
                if newest is None or parsed > newest:
                    newest = parsed
            if newest is not None:
                result[source_id] = newest
        return result

    def source_report(self, output: str | Path | None = None) -> list[dict[str, Any]]:
        today = datetime.now().astimezone().date().isoformat()
        cutoff = (datetime.now().astimezone() - timedelta(days=365)).date().isoformat()
        rows = self._core.execute(
            """SELECT s.id,s.name,s.organization_level,s.allowed_hosts,
                      s.discovery_only,
                      (SELECT COUNT(*) FROM pages p WHERE p.source_id=s.id) AS pages,
                      (SELECT COUNT(*) FROM pages p WHERE p.source_id=s.id AND
                        (lower(p.url) LIKE '%news%' OR lower(p.url) LIKE '%notice%' OR
                         lower(p.url) LIKE '%announcement%' OR lower(p.url) LIKE '%xwdt%' OR
                         lower(p.url) LIKE '%tzgg%' OR p.page_kind IN ('news_article','news_listing'))) AS publication_pages,
                      (SELECT COUNT(*) FROM pages p WHERE p.source_id=s.id AND p.value_score >= 16
                        AND (p.duplicate_of IS NULL OR p.duplicate_of='')) AS indexable_pages,
                      (SELECT COUNT(*) FROM pages p WHERE p.source_id=s.id AND p.page_kind='news_article'
                        AND p.value_score >= 40 AND (p.duplicate_of IS NULL OR p.duplicate_of='')) AS indexable_news_pages,
                      (SELECT COUNT(*) FROM articles a WHERE a.source_id=s.id) AS articles,
                      (SELECT MAX(a.published_at) FROM articles a WHERE a.source_id=s.id) AS latest_published_at,
                      latest_article.url AS article_url,
                      latest_article.title AS article_title,
                      latest_article.last_seen AS article_last_seen,
                      (SELECT MAX(p.fetched_at) FROM pages p WHERE p.source_id=s.id
                       AND p.status >= 200 AND p.status < 300 AND COALESCE(p.error,'')='') AS latest_successful_fetch_at,
                      (SELECT MAX(f.fetched_at) FROM frontier f WHERE f.source_id=s.id
                       AND f.status IN ('done','error') AND f.fetched_at IS NOT NULL) AS latest_attempt_at,
                      (SELECT COUNT(*) FROM articles a WHERE a.source_id=s.id AND a.published_at >= ? AND a.published_at <= ?) AS recent_articles,
                      (SELECT COUNT(*) FROM frontier f WHERE f.source_id=s.id AND f.status='pending') AS pending,
                      (SELECT COUNT(*) FROM pages p WHERE p.source_id=s.id AND p.error IS NOT NULL AND p.error != '') AS failed_pages,
                      (SELECT COUNT(*) FROM pages p WHERE p.source_id=s.id AND p.blocked_by_robots=1) AS robots_blocked,
                      (SELECT COUNT(*) FROM failures f WHERE f.source_id=s.id) AS retained_failure_urls,
                      (SELECT COALESCE(SUM(f.attempts),0) FROM failures f WHERE f.source_id=s.id) AS retained_failure_attempts,
                      (SELECT MAX(f.last_seen) FROM failures f WHERE f.source_id=s.id) AS latest_failure_at
               FROM sources s
               LEFT JOIN articles latest_article ON latest_article.url=(
                   SELECT a.url FROM articles a WHERE a.source_id=s.id
                   ORDER BY COALESCE(a.published_at,'') DESC,a.last_seen DESC,a.url LIMIT 1
               )
               ORDER BY s.id""",
            (cutoff, today),
        ).fetchall()
        # Keep source IDs with their exact article details after selecting one
        # latest article row per source through the indexed articles.url key.
        # The report query's selected fields are projected below from that row.
        outbox_rows = self._core.execute(
            "SELECT event_id,entity_key,status,created_at,updated_at FROM sync_outbox"
        )
        sync_by_source: dict[str, dict[str, Any]] = {}
        source_ids = {str(row["id"]) for row in rows}
        while event_batch := outbox_rows.fetchmany(4096):
            for event in event_batch:
                source_id = str(event["entity_key"]).partition(":")[0]
                if source_id not in source_ids:
                    continue
                sync = sync_by_source.setdefault(source_id, _empty_source_sync_counts())
                sync["sync_outbox_events"] += 1
                status = str(event["status"])
                if status == "acked":
                    sync["sync_acked_events"] += 1
                    ack_at = str(event["updated_at"] or "")
                    event_order = (ack_at, str(event["event_id"]))
                    previous_order = (
                        str(sync["latest_sync_ack_at"] or ""),
                        str(sync["latest_sync_ack_event_id"] or ""),
                    )
                    if ack_at and event_order > previous_order:
                        sync["latest_sync_ack_at"] = ack_at
                        sync["latest_sync_ack_event_id"] = str(event["event_id"])
                        try:
                            created = datetime.fromisoformat(str(event["created_at"]))
                            acknowledged = datetime.fromisoformat(ack_at)
                            sync["last_acked_event_lag_seconds"] = max(
                                0, int((acknowledged - created).total_seconds())
                            )
                        except (TypeError, ValueError):
                            sync["last_acked_event_lag_seconds"] = None
                elif status in {"pending", "batched"}:
                    sync["sync_pending_events"] += 1
                    created_at = str(event["created_at"] or "")
                    if created_at and (
                        sync["oldest_pending_event_created_at"] is None
                        or created_at < sync["oldest_pending_event_created_at"]
                    ):
                        sync["oldest_pending_event_created_at"] = created_at
                elif status == "failed":
                    sync["sync_failed_events"] += 1
                    failed_at = str(event["updated_at"] or "")
                    if failed_at and (
                        sync["latest_sync_failure_at"] is None
                        or failed_at > sync["latest_sync_failure_at"]
                    ):
                        sync["latest_sync_failure_at"] = failed_at
                else:
                    sync["sync_other_events"] += 1

        report = []
        for row in rows:
            item = dict(row)
            item["latest_article_url"] = item.pop("article_url")
            item["latest_article_title"] = item.pop("article_title")
            item["latest_article_seen_at"] = item.pop("article_last_seen")
            item["allowed_hosts"] = json.loads(item["allowed_hosts"] or "[]")
            item["discovery_only"] = bool(item["discovery_only"])
            item["has_publication"] = bool(item["articles"] or item["publication_pages"])
            item["has_publish_channel"] = item["has_publication"]
            item["recent_365d"] = bool(item["recent_articles"])
            sync = dict(sync_by_source.get(str(item["id"]), _empty_source_sync_counts()))
            sync.pop("latest_sync_ack_event_id", None)
            item.update(sync)
            item["sync_event_denominator"] = item["sync_outbox_events"]
            item["sync_denominator_basis"] = "sync_outbox_events"
            item["scope"] = (
                "supplemental"
                if item["id"].startswith("supplemental-")
                else "unit"
                if item["id"].startswith("unit-")
                else "core"
            )
            report.append(item)
        if output:
            target = Path(output)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        return report

    def rescore_pages(
        self,
        batch_size: int = 1000,
        page_urls: set[str] | None = None,
    ) -> dict[str, int]:
        """Rescore the saved page inventory without reparsing or networking.

        This fast pass is useful for a large existing archive: it uses saved
        titles/article metadata, URL signals, status and duplicate hashes.  A
        later ``reindex`` can still perform the more expensive HTML reparse
        when extraction rules themselves change.
        """
        from .scoring import document_asset_url, score_page

        duplicate_rows = self._core.execute(
            """SELECT sha256,url AS first_url FROM (
                   SELECT sha256,url,
                          count(*) OVER (PARTITION BY sha256) AS copies,
                          row_number() OVER (
                              PARTITION BY sha256
                              ORDER BY CASE WHEN EXISTS (
                                  SELECT 1 FROM articles a
                                  WHERE a.url=ranked.url
                              ) THEN 0 ELSE 1 END,
                              fetched_at,url
                          ) AS keeper_rank
                   FROM pages ranked WHERE sha256 IS NOT NULL AND sha256 != ''
               ) WHERE copies > 1 AND keeper_rank=1"""
        ).fetchall()
        duplicate_first = {str(row["sha256"]): str(row["first_url"]) for row in duplicate_rows}
        page_query = """SELECT p.*,
                      (SELECT a.title FROM articles a
                       WHERE a.url=p.url OR a.url=p.final_url OR a.url=p.canonical_url LIMIT 1) AS article_title,
                      (SELECT a.body_text FROM articles a
                       WHERE a.url=p.url OR a.url=p.final_url OR a.url=p.canonical_url LIMIT 1) AS article_body,
                      (SELECT a.published_at FROM articles a
                       WHERE a.url=p.url OR a.url=p.final_url OR a.url=p.canonical_url LIMIT 1) AS article_published
               FROM pages p"""
        page_params: tuple[Any, ...] = ()
        if page_urls:
            placeholders = ",".join("?" for _ in page_urls)
            page_query += f" WHERE p.url IN ({placeholders})"
            page_params = tuple(sorted(page_urls))
        rows = self._core.execute(page_query, page_params).fetchall()
        updates: list[tuple[Any, ...]] = []
        scored = 0
        indexable = 0
        for row in rows:
            keeper = duplicate_first.get(str(row["sha256"]), "")
            duplicate_of = keeper if keeper and row["url"] != keeper else ""
            article_body = row["article_body"] or ""
            result = score_page(
                url=row["url"],
                final_url=row["final_url"] or row["url"],
                title=row["article_title"] or row["title"] or "",
                body_text=article_body[:8000],
                status=int(row["status"] or 0),
                content_type=row["content_type"] or "",
                has_article=bool(row["article_body"] is not None),
                published_at=row["article_published"] or row["published_at"] or "",
                document_link_count=int(
                    document_asset_url(row["final_url"] or row["url"])
                    and "html" not in (row["content_type"] or "").lower()
                ),
                duplicate=bool(duplicate_of),
                blocked_by_robots=bool(row["blocked_by_robots"]),
            )
            updates.append(
                (
                    result.page_kind,
                    result.access_mode,
                    result.value_score,
                    result.value_tier,
                    json.dumps(result.score_reasons, ensure_ascii=False),
                    result.published_at,
                    duplicate_of,
                    row["url"],
                )
            )
            scored += 1
            indexable += int(result.value_score >= 16 and not duplicate_of)
            if len(updates) >= batch_size:
                self._core.executemany(
                    """UPDATE pages SET page_kind=?,access_mode=?,value_score=?,value_tier=?,
                       score_reasons=?,published_at=?,duplicate_of=? WHERE url=?""",
                    updates,
                )
                self._core.commit()
                updates.clear()
        if updates:
            self._core.executemany(
                """UPDATE pages SET page_kind=?,access_mode=?,value_score=?,value_tier=?,
                   score_reasons=?,published_at=?,duplicate_of=? WHERE url=?""",
                updates,
            )
            self._core.commit()
        self._core.execute(
            """UPDATE assets SET value_score=(SELECT p.value_score FROM pages p WHERE p.url=assets.url),
               score_reasons=(SELECT p.score_reasons FROM pages p WHERE p.url=assets.url),
               access_mode=(SELECT p.access_mode FROM pages p WHERE p.url=assets.url)
               WHERE EXISTS (SELECT 1 FROM pages p WHERE p.url=assets.url)"""
        )
        self._core.commit()
        return {"scored": scored, "indexable": indexable, "duplicates": len(duplicate_rows)}

    def backfill_assets_from_pages(self, *, urls: set[str] | None = None) -> dict[str, int]:
        """Normalize legacy document responses, optionally limited to exact requested URLs."""
        scanned = 0
        saved = 0
        if urls is not None and not urls:
            return {"scanned": scanned, "saved": saved}
        url_filter = " AND p.url IN (SELECT value FROM json_each(?))" if urls is not None else ""
        params = (json.dumps(sorted(urls)),) if urls is not None else ()
        for row in self._core.execute(
            f"""SELECT p.url,p.final_url,p.discovered_from,p.raw_path,p.sha256,p.content_type,
                      p.access_mode,p.value_score,p.score_reasons,p.page_kind,p.blocked_by_robots,
                      p.error,p.fetched_at,s.discovery_only,a.url AS existing_asset
               FROM pages p
               LEFT JOIN assets a ON a.url=p.url
               LEFT JOIN sources s ON s.id=p.source_id
               WHERE p.status=200 AND p.raw_path IS NOT NULL AND p.raw_path != ''
                 AND (a.url IS NULL OR p.page_kind='feed' OR (
                     a.status='error' AND a.access_mode='public'
                     AND julianday(a.fetched_at)<=julianday(p.fetched_at)
                 )){url_filter}""",
            params,
        ).fetchall():
            url = row["url"]
            target = row["final_url"] or url
            content_type = (row["content_type"] or "").partition(";")[0].strip().lower()
            if not document_asset_url(target) or content_type.startswith(
                ("text/html", "application/xhtml", "text/xml", "application/xml", "application/rss")
            ):
                continue
            is_feed = row["page_kind"] == "feed"
            if (is_feed or row["existing_asset"]) and (
                row["access_mode"] != "public"
                or row["blocked_by_robots"]
                or row["error"]
                or row["discovery_only"] != 0
                or not row["sha256"]
                or not same_origin(url, target)
            ):
                continue
            path = archive_file(self.data_dir, row["raw_path"], "pages")
            if path is None:
                continue
            try:
                body = path.read_bytes()
            except OSError:
                continue
            if row["sha256"] and sha256_bytes(body) != row["sha256"]:
                continue
            if (
                row["existing_asset"]
                and not is_feed
                and (
                    not body
                    or document_download_error(url, body)
                    or (
                        content_type.startswith(_OPEN_XML_MIME_PREFIX)
                        and not _verified_legacy_office_mime(url, content_type, body)
                    )
                )
            ):
                continue
            mime_type = row["content_type"] or "application/octet-stream"
            value_score = int(row["value_score"] or 0)
            classification = None
            if is_feed:
                mime_type = _verified_legacy_office_mime(url, content_type, body)
                if not mime_type:
                    continue
                classification = score_page(
                    url=url,
                    final_url=target,
                    title=target.rsplit("/", 1)[-1],
                    status=200,
                    content_type=mime_type,
                    document_link_count=1,
                )
                if classification.page_kind != "document" or classification.access_mode != "public":
                    continue
                value_score = classification.value_score
                reasons = classification.score_reasons
            else:
                try:
                    reasons = json.loads(row["score_reasons"] or "[]")
                except json.JSONDecodeError:
                    reasons = []
            scanned += 1
            if classification is not None:
                scored_reasons = json.dumps(classification.score_reasons, ensure_ascii=False)
                updated = self._core.execute(
                    """UPDATE pages SET page_kind='document',value_score=?,value_tier=?,score_reasons=?
                       WHERE url=? AND page_kind='feed' AND sha256=? AND raw_path=?
                         AND status=200 AND access_mode='public' AND blocked_by_robots=0
                         AND coalesce(error,'')=''""",
                    (
                        value_score,
                        classification.value_tier,
                        scored_reasons,
                        url,
                        row["sha256"],
                        row["raw_path"],
                    ),
                )
                if not updated.rowcount:
                    self._core.commit()
                    continue
                # Recheck under the same SQLite write transaction as the page change.
                existing_asset = self._core.execute(
                    "SELECT 1 FROM assets WHERE url=?", (url,)
                ).fetchone()
                if existing_asset:
                    # Only repair a score copied verbatim from this very capture.
                    self._core.execute(
                        """UPDATE assets SET value_score=?,score_reasons=? WHERE url=? AND sha256=?
                           AND status='ok' AND access_mode='public' AND value_score=?
                           AND score_reasons=?""",
                        (
                            value_score,
                            scored_reasons,
                            url,
                            row["sha256"],
                            row["value_score"],
                            row["score_reasons"],
                        ),
                    )
                    self._core.commit()
                    continue
            saved_path = self.save_asset(
                url=url,
                source_url=row["discovered_from"] or "",
                body=body,
                mime_type=mime_type,
                access_mode=row["access_mode"] or "unknown",
                value_score=value_score,
                score_reasons=reasons if isinstance(reasons, list) else [],
                backfill_fetched_at=row["fetched_at"] or "",
            )
            saved += int(saved_path is not None)
        return {"scanned": scanned, "saved": saved}

    def retext_article_bodies(self, source_ids: set[str] | None = None) -> dict[str, int]:
        """Recompute article ``body_text`` from stored ``body_html``.

        Cheap alternative to a full reindex when only the plain-text
        rendering changed: ``body_html``/``body_markdown``/media are
        untouched, and only rows whose text actually changes get a new
        ``content_hash`` so ``sync-backfill`` enqueues exactly those.
        """
        from bs4 import BeautifulSoup

        from .extract import _block_text

        scanned = 0
        changed = 0
        # Keyset pagination keeps memory bounded: iterating a Core result is a
        # fetchall, so walking the whole table in one query would buffer every
        # body_html/body_text pair at once.
        last_url = ""
        batch_size = 500
        while True:
            clauses = ["url > ?"]
            params: list[Any] = [last_url]
            if source_ids:
                placeholders = ",".join("?" for _ in source_ids)
                clauses.append(f"source_id IN ({placeholders})")
                params.extend(sorted(source_ids))
            params.append(batch_size)
            rows = self._core.execute(
                f"""SELECT url,body_html,body_text FROM articles
                    WHERE {" AND ".join(clauses)} ORDER BY url LIMIT ?""",
                params,
            ).fetchall()
            if not rows:
                break
            for row in rows:
                scanned += 1
                body_html = str(row["body_html"] or "")
                if not body_html:
                    continue
                new_text = _block_text(BeautifulSoup(body_html, "html.parser"))
                if new_text != str(row["body_text"] or ""):
                    self._core.execute(
                        "UPDATE articles SET body_text=?,content_hash=? WHERE url=?",
                        (
                            new_text,
                            sha256_bytes(new_text.encode("utf-8", errors="replace")),
                            row["url"],
                        ),
                    )
                    changed += 1
            last_url = str(rows[-1]["url"])
            self._core.commit()
        self._core.commit()
        return {"scanned": scanned, "changed": changed}

    def reindex_extractions(
        self,
        source_ids: set[str] | None = None,
        page_urls: set[str] | None = None,
        *,
        after_url: str = "",
        limit: int = 0,
    ) -> dict[str, int]:
        """Re-run the parser over saved HTML without making network requests.

        Source and page subsets let targeted repairs finish without rescanning
        the entire archive after an extraction or classification change.  The
        URL cursor and optional limit make a large historical repair resumable.
        """
        if limit < 0:
            raise ValueError("reindex limit must not be negative")
        from .crawl import MIN_DEDUP_BODY_TEXT_CHARS, _decode
        from .extract import article_document_urls, extract_page
        from .scoring import document_asset_url, score_page

        scanned = 0
        last_url = after_url
        articles = 0
        enqueued = 0
        removed = 0
        document_articles_removed = 0
        content_duplicates = 0
        tombstones: dict[str, tuple[str, str]] = {}
        # Article removal is deferred to a second phase.  A page saved under
        # its normalized canonical URL (http -> https scheme upgrade) can be
        # followed by its same-bytes twin page, whose duplicate removal keys
        # include that very canonical URL; deleting inside the loop removed
        # the freshly saved article.  Collect candidates here and delete only
        # URLs this pass never saved.
        pending_removals: set[str] = set()
        saved_urls: set[str] = set()
        max_reindex_bytes = 8 * 1024 * 1024
        source_hosts = {
            str(row["id"]): (
                json.loads(row["allowed_hosts"] or "[]"),
                json.loads(row["blocked_hosts"] or "[]"),
            )
            for row in self._core.execute("SELECT id,allowed_hosts,blocked_hosts FROM sources")
        }

        def remove_article(url: str) -> int:
            previous = self._core.execute(
                "SELECT source_id,content_hash,last_seen FROM articles WHERE url=?", (url,)
            ).fetchone()
            deleted = self._core.execute("DELETE FROM articles WHERE url=?", (url,)).rowcount
            if deleted and previous:
                revision_seed = json.dumps(
                    {
                        "canonical_url": url,
                        "content_hash": previous["content_hash"] or "",
                        "last_seen": previous["last_seen"] or "",
                        "tombstone": True,
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                )
                tombstones[url] = (
                    str(previous["source_id"]),
                    sha256_bytes(revision_seed.encode("utf-8")),
                )
            return deleted

        def remove_article_with_media(url: str) -> int:
            """Delete one article and detach media owned by that article.

            The ``media.article_url`` owner must be cleared before the
            ``articles`` row is deleted: the foreign key is enforced, so
            detaching afterwards would fail the delete.  Only removal keys
            run the detach; retained articles keep their owner while their
            relationships are rebuilt below, avoiding a full-table scan on
            the unindexed column for every page.
            """

            self._core.execute("DELETE FROM article_media WHERE article_url=?", (url,))
            self._core.execute("UPDATE media SET article_url=NULL WHERE article_url=?", (url,))
            deleted = remove_article(url)
            return deleted

        # Avoid one duplicate lookup query per page.  The archive is large
        # enough that the old ``duplicate_page_url`` call turned reindexing
        # into an hours-long sequence of random SQLite reads.  Build a small
        # first-seen map while streaming the page table instead.  Ordering by
        # digest first lets SQLite group duplicate candidates during the
        # sort; ordering the whole table by article priority first causes a
        # much larger temporary sort and excessive read amplification.
        duplicate_first: dict[str, str] = {}
        duplicate_seen: dict[str, str] = {}
        for duplicate_row in self._core.execute(
            """SELECT p.sha256,p.url FROM pages p
               LEFT JOIN articles a ON a.url=p.url
               WHERE p.sha256 IS NOT NULL AND p.sha256 != ''
               ORDER BY p.sha256,
               CASE WHEN a.url IS NOT NULL THEN 0 ELSE 1 END,
               p.fetched_at,p.url"""
        ):
            digest = str(duplicate_row["sha256"])
            url = str(duplicate_row["url"])
            if digest in duplicate_seen:
                duplicate_first.setdefault(digest, duplicate_seen[digest])
            else:
                duplicate_seen[digest] = url
        # Byte-identical twins are only one duplicate shape.  Indico event
        # pages (pnp) render the same body at /event/N/, /event/N/overview
        # and /event/N/?note=M with per-request markup, and mcip mirrors some
        # articles at several list.htm URLs; the crawl-time content dedup
        # (#82) cannot retroactively separate rows earlier runs already
        # saved.  Seed a per-source keeper map from the article table so the
        # same-content check below resolves those historical duplicates too.
        # The crawl-time MIN_DEDUP_BODY_TEXT_CHARS floor applies here as
        # well: image-only photo albums share tiny (even empty) bodies and
        # must never be merged.  Prefer https, then the shortest/earliest
        # URL, so the bare /event/N/ wins over ?note= and /overview twins.
        content_keeper: dict[tuple[str, str], str] = {}
        for content_row in self._core.execute(
            """SELECT source_id,content_hash,url FROM articles
               WHERE content_hash IS NOT NULL AND content_hash != ''
               AND length(body_text) >= ?""",
            (MIN_DEDUP_BODY_TEXT_CHARS,),
        ):
            content_key = (str(content_row["source_id"]), str(content_row["content_hash"]))
            candidate = str(content_row["url"])
            existing = content_keeper.get(content_key)
            if existing is None or _canonical_url_rank(candidate) < _canonical_url_rank(existing):
                content_keeper[content_key] = candidate
        page_query = (
            "SELECT * FROM pages WHERE status=200 AND raw_path IS NOT NULL AND raw_path != ''"
        )
        page_params: tuple[str, ...] = ()
        if source_ids:
            placeholders = ",".join("?" for _ in source_ids)
            page_query += f" AND source_id IN ({placeholders})"
            page_params = tuple(sorted(source_ids))
        if page_urls:
            placeholders = ",".join("?" for _ in page_urls)
            page_query += f" AND url IN ({placeholders})"
            page_params += tuple(sorted(page_urls))
        if after_url:
            page_query += " AND url > ?"
            page_params += (after_url,)
        page_query += " ORDER BY url"
        if limit:
            page_query += " LIMIT ?"
            page_params += (limit,)
        rows = self._core.execute(page_query, page_params)
        for row in rows:
            last_url = str(row["url"])
            content_type = (row["content_type"] or "").lower()
            if content_type and "html" not in content_type and "xhtml" not in content_type:
                continue
            raw_path = archive_file(self.data_dir, row["raw_path"], "pages")
            if raw_path is None:
                continue
            scanned += 1
            try:
                body = raw_path.read_bytes()
                digest = sha256_bytes(body)
                if row["sha256"] and digest != row["sha256"]:
                    continue
                if looks_like_asset(row["final_url"] or row["url"]) or looks_like_binary(body):
                    document_url = row["final_url"] or row["url"]
                    document_title = Path(urlsplit(document_url).path).name or "document"
                    document_result = score_page(
                        url=row["url"],
                        final_url=document_url,
                        title=document_title,
                        body_text="",
                        status=row["status"],
                        content_type=content_type,
                        document_link_count=1,
                    )
                    self._core.execute(
                        """UPDATE pages SET title=?,page_kind=?,access_mode=?,value_score=?,
                           value_tier=?,score_reasons=?,published_at='',duplicate_of=NULL
                           WHERE url=?""",
                        (
                            document_title,
                            document_result.page_kind,
                            document_result.access_mode,
                            document_result.value_score,
                            document_result.value_tier,
                            json.dumps(document_result.score_reasons, ensure_ascii=False),
                            row["url"],
                        ),
                    )
                    keys = {row["url"], row["final_url"], row["canonical_url"]}
                    pending_removals.update(filter(None, keys))
                    if scanned % 500 == 0:
                        self._core.commit()
                    continue
                if len(body) > max_reindex_bytes:
                    oversized_reason = json.dumps(["oversized_html"], ensure_ascii=False)
                    self._core.execute(
                        """UPDATE pages SET page_kind='oversized',access_mode='unknown',
                           value_score=0,value_tier='audit_only',score_reasons=?
                           WHERE url=?""",
                        (oversized_reason, row["url"]),
                    )
                    keys = {row["url"], row["final_url"], row["canonical_url"]}
                    pending_removals.update(filter(None, keys))
                    if scanned % 500 == 0:
                        self._core.commit()
                    continue
                content_type = row["content_type"] or ""
                html = _decode(body, {"content-type": content_type})
                page = extract_page(
                    row["final_url"] or row["url"],
                    html,
                    content_type or "text/html",
                    row["source_id"],
                )
            except (OSError, UnicodeError):
                continue
            duplicate_of = duplicate_first.get(digest)
            if duplicate_of == row["url"]:
                duplicate_of = None
            article = page.article
            if article:
                # A redirect can make the extracted canonical URL leave the
                # source that fetched the page.  Reindexing must apply the
                # same host ownership rule as network crawling instead of
                # persisting a publication under the wrong source.
                owner_id = source_id_for_url(article.url, source_hosts)
                if not owner_id:
                    article = None
                else:
                    article.source_id = owner_id
            if (
                article
                and not duplicate_of
                and len(article.body_text.strip()) >= MIN_DEDUP_BODY_TEXT_CHARS
            ):
                content_key = (
                    article.source_id,
                    sha256_bytes(article.body_text.encode("utf-8", errors="replace")),
                )
                keeper = content_keeper.get(content_key)
                if keeper is not None and keeper != article.url:
                    duplicate_of = keeper
                    content_duplicates += 1
                else:
                    content_keeper[content_key] = article.url
            documents = {target for target in page.links if document_asset_url(target)}
            result = score_page(
                url=row["url"],
                final_url=row["final_url"] or row["url"],
                title=page.title,
                body_text=article.body_text if article else "",
                html=html,
                status=row["status"],
                content_type=content_type or "text/html",
                has_article=article is not None,
                published_at=article.published_at if article else "",
                link_count=len(page.links),
                article_links=page.links,
                document_link_count=len(documents),
                duplicate=bool(duplicate_of),
            )
            self._core.execute(
                """UPDATE pages SET page_kind=?,access_mode=?,value_score=?,value_tier=?,score_reasons=?,
                   published_at=?,duplicate_of=? WHERE url=?""",
                (
                    result.page_kind,
                    result.access_mode,
                    result.value_score,
                    result.value_tier,
                    json.dumps(result.score_reasons, ensure_ascii=False),
                    result.published_at,
                    duplicate_of,
                    row["url"],
                ),
            )
            for target in page.links:
                kind = "asset" if looks_like_asset(target) else "page"
                self._core.execute(
                    "INSERT OR IGNORE INTO links(source_url,target_url,source_id,kind,discovered_at) "
                    "VALUES(?,?,?,?,?)",
                    (row["url"], target, row["source_id"], kind, utc_now()),
                )
                # Reindexing is an offline metadata repair. Link discovery is
                # persisted above for audit, but only a crawl run may mutate
                # the fetch frontier.
            for target, published_at in page.link_dates.items():
                self.save_article_hint(target, published_at, row["url"])
            keys = {row["url"], row["final_url"], row["canonical_url"]}
            if article and result.value_score >= 16 and not duplicate_of:
                hint = ""
                for key in filter(None, keys):
                    hint = self.article_hint(key)
                    if hint:
                        break
                if hint and not article.published_at:
                    article.published_at = hint
                links = article_document_urls(
                    article,
                    documents,
                    page_html=html,
                    allow_smile_word_forms=(
                        row["status"] == 200
                        and row["access_mode"] == "public"
                        and result.access_mode == "public"
                        and not row["blocked_by_robots"]
                    ),
                )
                _, created = self._save_article_with_sync_event(article, document_urls=links)
                enqueued += int(created)
                # Keep the previous relationships if the new snapshot could
                # not be saved, e.g. because a downloaded file disappeared.
                for key in filter(None, keys):
                    self._core.execute("DELETE FROM article_media WHERE article_url=?", (key,))
                # Reindexing is intentionally offline.  Reattach any image
                # URLs that were already downloaded instead of silently
                # dropping the article_media relationships when the old
                # extraction is replaced.
                for image in article.images:
                    media_row = self._core.execute(
                        "SELECT local_path FROM media WHERE url=?", (image.url,)
                    ).fetchone()
                    if not media_row:
                        continue
                    self._core.execute(
                        """INSERT INTO article_media(article_url,image_url,local_path,alt,title,caption,created_at)
                           VALUES(?,?,?,?,?,?,?)
                           ON CONFLICT(article_url,image_url) DO UPDATE SET
                           local_path=excluded.local_path,alt=excluded.alt,title=excluded.title,
                           caption=excluded.caption""",
                        (
                            article.url,
                            image.url,
                            media_row["local_path"] or "",
                            image.alt,
                            image.title,
                            image.caption,
                            utc_now(),
                        ),
                    )
                self._core.commit()
                articles += 1
                saved_urls.add(article.url)
                # Retire the stale rows this page replaces (e.g. the http
                # orphan left behind by the https scheme upgrade).  Deferred:
                # a later twin page's removal keys must not delete the row
                # just saved.
                pending_removals.update(key for key in filter(None, keys) if key != article.url)
            else:
                pending_removals.update(filter(None, keys))
            # Committing once per page turns this pass into millions of
            # synchronous SQLite fsyncs.  Keep the same transactionally
            # consistent result while amortizing the cost over small batches.
            if scanned % 500 == 0:
                self._core.commit()
        self._core.commit()
        # Second removal phase: drop every candidate this pass did not save.
        # Tombstone collection and media detachment keep their usual semantics.
        for url in sorted(pending_removals - saved_urls):
            removed += remove_article_with_media(url)
        if pending_removals:
            self._core.commit()
        # Older runs could have treated a non-HTML document URL as an article
        # when the origin returned an HTML error shell.  Keep those documents
        # in ``assets``/``pages`` but remove the misleading article records.
        document_rows = self._core.execute("SELECT url FROM articles")
        for row in document_rows:
            if not document_asset_url(row["url"]):
                continue
            url = row["url"]
            document_articles_removed += remove_article_with_media(url)
        if document_articles_removed:
            self._core.commit()
        if tombstones:
            self._core.commit()
            outbox = IngestionOutbox(self.database)
            for canonical_url, (source_id, revision_hash) in sorted(tombstones.items()):
                source = self.source_descriptor(source_id)
                if source.discovery_only:
                    continue
                outbox.enqueue_publication(
                    TombstonePublication(
                        sourceId=source_id,
                        canonicalUrl=canonical_url,
                        revisionHash=revision_hash,
                        observedAt=utc_now(),
                    ),
                    source=source,
                )
        return {
            "scanned": scanned,
            "last_url": last_url,
            "articles": articles,
            "enqueued": enqueued,
            "removed": removed,
            "document_articles_removed": document_articles_removed,
            "content_duplicates": content_duplicates,
        }
