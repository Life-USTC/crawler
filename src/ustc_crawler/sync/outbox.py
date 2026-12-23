from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import uuid
from collections.abc import Callable, Iterable
from contextlib import nullcontext
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path
from typing import NamedTuple
from urllib.parse import urlsplit

from bs4 import BeautifulSoup
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from ..archive_paths import archive_file, blob_key
from ..canonicalize import (
    DOCUMENT_HEADER_BYTES,
    MAX_ARCHIVED_VIDEO_BYTES,
    VIDEO_HEADER_BYTES,
    asset_path_for_suffix,
    is_video_asset,
    looks_like_document_error,
    normalize_url,
    office_viewer_document_url,
    video_file,
)
from ..db.engine import Database
from ..db.models import SyncBatch, SyncBatchItem, SyncOutbox, SyncRun
from ..db.uow import transaction
from ..extract import smile_word_form_urls
from ..models import ArticleDocument, sanitize_text
from ..routing import SMILE_SOURCE_ID, is_smile_word_form
from .attachment_titles import attachment_titles, vsb_appendix_sort_orders
from .models import (
    INGESTION_PROTOCOL_VERSION,
    MAX_INLINE_OBJECT_SIZE,
    MAX_OBJECT_SIZE,
    MAX_PUBLICATION_BATCH_ITEMS,
    MAX_PUBLICATION_BATCH_SOURCES,
    MAX_PUBLICATION_OBJECTS,
    IngestionBatch,
    IngestionBatchResponse,
    IngestionPublication,
    LocalObjectManifest,
    ObjectKind,
    ObjectManifest,
    PublicationItem,
    PublicationSourceDescriptor,
    TombstonePublication,
    build_ingestion_batch,
    build_publication,
    canonical_json,
)

type LocalObjectInput = str | Path | tuple[str | Path, str]
DEFAULT_MAX_BATCH_BYTES = 2 * 1024 * 1024
MAX_ERROR_DETAIL_CHARS = 500


class BatchObject(NamedTuple):
    item_key: str
    manifest: LocalObjectManifest


def sanitize_error_detail(detail: str) -> str:
    """Flatten whitespace and bound a persisted error response excerpt."""

    return " ".join(detail.split())[:MAX_ERROR_DETAIL_CHARS]


BATCH_STATUSES = frozenset({"pending", "uploading", "acked", "partial", "failed", "superseded"})
RELEASABLE_ITEM_STATUSES = frozenset({"pending", "uploading", "failed"})
RELEASABLE_OUTBOX_STATUSES = frozenset({"pending", "batched", "uploading", "failed"})


def _unfinished_batch_events(
    session: Session,
    batch_id: str,
) -> tuple[list[SyncBatchItem], list[SyncOutbox]]:
    """Read and validate membership in the original event claim order."""
    batch_items = list(
        session.scalars(
            select(SyncBatchItem)
            .where(SyncBatchItem.batch_id == batch_id)
            .order_by(SyncBatchItem.item_key)
        ).all()
    )
    outbox_rows = list(
        session.scalars(
            select(SyncOutbox)
            .where(SyncOutbox.batch_id == batch_id)
            .order_by(SyncOutbox.created_at.desc(), SyncOutbox.event_id)
        ).all()
    )
    if {item.item_key for item in batch_items} != {row.event_id for row in outbox_rows}:
        raise ValueError("batch item and outbox membership mismatch")
    if any(item.status not in RELEASABLE_ITEM_STATUSES for item in batch_items):
        raise ValueError("batch contains completed or rejected items")
    if any(row.status not in RELEASABLE_OUTBOX_STATUSES for row in outbox_rows):
        raise ValueError("batch contains completed outbox events")
    return batch_items, outbox_rows


def _release_batch_events(
    session: Session,
    batch: SyncBatch,
    *,
    error: str,
) -> tuple[list[SyncBatchItem], list[SyncOutbox]]:
    """Supersede a batch and return its unfinished events to the pending outbox."""
    batch_items, outbox_rows = _unfinished_batch_events(session, batch.id)
    now = datetime.now().astimezone().isoformat(timespec="seconds")
    batch.status = "superseded"
    batch.next_attempt_at = None
    batch.locked_until = None
    batch.last_error = error
    batch.updated_at = now
    for row in outbox_rows:
        row.batch_id = None
        row.status = "pending"
        row.next_attempt_at = None
        row.locked_until = None
        row.response_json = None
        row.last_error = None
        row.updated_at = now
    return batch_items, outbox_rows


class _DocumentErrorPage(ValueError):
    """The archived bytes are a failure page, despite the recorded success."""


def _sha256_file(path: Path) -> tuple[str, int, bytes]:
    digest = hashlib.sha256()
    size = 0
    head = b""
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            if not size:
                head = chunk[:DOCUMENT_HEADER_BYTES]
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size, head


def _content_type(value: str) -> str:
    # Server validation intentionally rejects parameters such as charset=utf-8.
    return value.split(";", 1)[0].strip().lower()


_OFFICE_PARTS = {
    ".docx": (b"word/", "wordprocessingml.document"),
    ".xlsx": (b"xl/", "spreadsheetml.sheet"),
    ".pptx": (b"ppt/", "presentationml.presentation"),
}


def _document_label(path: Path, source_url: str, content_type: str, head: bytes) -> tuple[str, str]:
    """Correct known bad download labels without renaming content-addressed files."""
    if (
        content_type in {"text/plain", "application/octet-stream"}
        and head.startswith(b"PK\x03\x04")
        and b"[Content_Types].xml" in head
    ):
        suffix = Path(asset_path_for_suffix(urlsplit(source_url).path)).suffix.lower()
        part = _OFFICE_PARTS.get(suffix)
        if part and part[0] in head:
            mime = "application/vnd.openxmlformats-officedocument." + part[1]
            return path.with_suffix(suffix).name, mime
    # Some CMS migrations copied an MP4 into an explicitly PDF-labeled path.
    # An ftyp box alone can also indicate an image or audio container.
    if content_type == "application/pdf" and head[4:12] == b"ftypisom":
        box_size = int.from_bytes(head[:4], "big")
        if 20 <= box_size <= len(head) and any(
            head[i : i + 4] == b"avc1" for i in range(16, box_size - 3, 4)
        ):
            return path.with_suffix(".mp4").name, "video/mp4"
    return path.name, content_type


def spool_bytes(
    data_dir: str | Path,
    body: bytes,
    *,
    kind: ObjectKind,
    content_type: str,
    sort_order: int | None = None,
    alt_text: str | None = None,
) -> LocalObjectManifest:
    """Atomically persist bytes in the local content-addressed sync spool."""

    limit = (
        MAX_INLINE_OBJECT_SIZE
        if kind in {"body_html", "body_markdown", "raw_page"}
        else MAX_OBJECT_SIZE
    )
    if len(body) > limit:
        raise ValueError(f"object exceeds server limit of {limit} bytes")
    digest = hashlib.sha256(body).hexdigest()
    root = Path(data_dir) / "sync-objects" / "sha256" / digest[:2]
    root.mkdir(parents=True, exist_ok=True)
    target = root / digest
    if target.exists():
        saved_digest, saved_size, _ = _sha256_file(target)
        if saved_digest != digest or saved_size != len(body):
            raise RuntimeError(f"content-addressed spool collision: {target}")
    else:
        fd, temporary_name = tempfile.mkstemp(prefix=f".{digest}.", dir=root)
        temporary = Path(temporary_name)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(body)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)
    return LocalObjectManifest(
        kind=kind,
        sha256=digest,
        size=len(body),
        contentType=_content_type(content_type),
        sortOrder=sort_order,
        altText=alt_text,
        local_path=str(target),
    )


def spool_file(
    path: str | Path,
    *,
    kind: ObjectKind,
    content_type: str,
    source_url: str | None = None,
    sort_order: int | None = None,
    alt_text: str | None = None,
) -> LocalObjectManifest:
    """Validate an existing file and create its immutable object manifest."""

    target = Path(path)
    digest, size, head = _sha256_file(target)
    if blob_key(target) is not None and target.stem != digest:
        raise ValueError("archived file content differs from its storage key")
    if kind == "asset" and looks_like_document_error(head):
        raise _DocumentErrorPage("archived document is an HTML error page")
    limit = (
        MAX_INLINE_OBJECT_SIZE
        if kind in {"body_html", "body_markdown", "raw_page"}
        else MAX_OBJECT_SIZE
    )
    if size > limit:
        raise ValueError(f"object exceeds server limit of {limit} bytes")
    mime = _content_type(content_type)
    filename = None
    if kind == "asset" and source_url:
        filename, mime = _document_label(target, source_url, mime, head)
    return LocalObjectManifest(
        kind=kind,
        sha256=digest,
        size=size,
        contentType=mime,
        filename=filename[:500] if filename else None,
        sourceUrl=source_url,
        sortOrder=sort_order,
        altText=alt_text,
        local_path=str(target),
    )


def wire_manifest(manifest: LocalObjectManifest) -> ObjectManifest:
    """Drop local-only paths before a manifest enters an HTTP payload."""

    return ObjectManifest.model_validate(manifest.model_dump(exclude={"local_path"}))


def _media_input(value: LocalObjectInput) -> tuple[Path, str]:
    if isinstance(value, tuple):
        path, content_type = value
        return Path(path), content_type
    return Path(value), "application/octet-stream"


def large_video_file(
    path: Path, size: int, content_type: str, *, source_url: str = "", filename: str = ""
) -> bool:
    """Check archived media before spooling or transmitting it."""
    if size <= MAX_ARCHIVED_VIDEO_BYTES:
        return False
    if is_video_asset(source_url, content_type) or is_video_asset(filename, content_type):
        return True
    with path.open("rb") as handle:
        head = handle.read(VIDEO_HEADER_BYTES)
    return video_file(path, head)


def spool_article_objects(
    article: ArticleDocument,
    data_dir: str | Path,
    *,
    asset_paths: dict[str, LocalObjectInput] | None = None,
) -> tuple[LocalObjectManifest, ...]:
    """Create immutable HTML/Markdown/asset objects for one article snapshot.

    Images are resolved by the server from ``imageSources`` when Markdown is
    rendered.  The crawler keeps source URLs in article metadata and does not
    require locally downloaded media for publication sync.
    """

    objects, _, _, _ = _spool_snapshot(article, data_dir, asset_paths)
    return objects


def _spool_snapshot(
    article: ArticleDocument,
    data_dir: str | Path,
    asset_paths: dict[str, LocalObjectInput] | None,
    previously_published: Callable[[], set[tuple[str, int]]] | None = None,
    defer_large_attachment: Callable[[str], None] | None = None,
) -> tuple[tuple[LocalObjectManifest, ...], dict[str, str], dict[str, str], str]:
    objects: list[LocalObjectManifest] = []
    aliases: dict[str, str] = {}
    names: dict[str, str] = {}
    if article.body_html:
        objects.append(
            spool_bytes(
                data_dir,
                sanitize_text(article.body_html).encode("utf-8"),
                kind="body_html",
                content_type="text/html",
            )
        )
    seen_assets: set[str] = set()
    asset_sha_by_url: dict[str, set[str]] = {}
    smile_forms: set[str] | None = None
    published: set[tuple[str, int]] | None = None
    for asset_url, value in sorted((asset_paths or {}).items()):
        if is_smile_word_form(asset_url, allow_http=True):
            if article.source_id != SMILE_SOURCE_ID:
                continue
            if smile_forms is None:
                smile_forms = smile_word_form_urls(
                    article.body_html, article.source_page_url or article.url
                )
            if asset_url not in smile_forms:
                continue
        path, content_type = _media_input(value)
        size = path.stat().st_size
        retained_video = large_video_file(
            path, size, content_type, source_url=asset_url, filename=path.name
        )
        defer = (
            defer_large_attachment if size > MAX_INLINE_OBJECT_SIZE and not retained_video else None
        )
        verify_previous = retained_video or defer is not None
        if verify_previous:
            if published is None:
                published = previously_published() if previously_published else set()
            if not published:
                if defer is not None:
                    defer(asset_url)
                continue
        # Every supplied path is a completed download. A file disappearing
        # between the snapshot and the read must fail the whole revision.
        try:
            manifest = spool_file(
                path, kind="asset", content_type=content_type, source_url=asset_url
            )
        except _DocumentErrorPage:
            # Legacy archives may contain HTTP 200 error pages. Other
            # documents on the same article are still valid.
            continue
        if verify_previous and (manifest.sha256, manifest.size) not in (published or set()):
            if defer is not None:
                defer(asset_url)
            continue
        asset_sha_by_url.setdefault(normalize_url(asset_url), set()).add(manifest.sha256)
        if manifest.sha256 in seen_assets:
            aliases[asset_url] = manifest.sha256
        else:
            if len(objects) >= MAX_PUBLICATION_OBJECTS:
                raise ValueError(f"publication exceeds limit of {MAX_PUBLICATION_OBJECTS} objects")
            seen_assets.add(manifest.sha256)
            objects.append(manifest)
    if (
        asset_sha_by_url
        and article.body_html
        and re.search(r"view\.officeapps\.live\.com/op/view\.aspx", article.body_html, re.I)
    ):
        for anchor in BeautifulSoup(article.body_html, "html.parser").find_all("a", href=True):
            viewer_url = str(anchor["href"])
            target = office_viewer_document_url(viewer_url)
            if target and len(asset_sha_by_url.get(target, ())) == 1:
                aliases[normalize_url(viewer_url)] = next(iter(asset_sha_by_url[target]))
    if seen_assets:
        names = attachment_titles(article, objects, aliases)
        sort_orders = vsb_appendix_sort_orders(article, objects, aliases, names)
        for index, obj in enumerate(objects):
            if obj.kind == "asset" and obj.sha256 in names:
                objects[index] = obj.model_copy(
                    update={
                        "filename": names[obj.sha256],
                        "sort_order": sort_orders.get(obj.sha256, obj.sort_order),
                    }
                )
    article, spooled_objects = _apply_verified_sudyfile_body_links(article, tuple(objects), names)
    if article.body_markdown:
        if len(spooled_objects) >= MAX_PUBLICATION_OBJECTS:
            raise ValueError(f"publication exceeds limit of {MAX_PUBLICATION_OBJECTS} objects")
        markdown_manifest = spool_bytes(
            data_dir,
            sanitize_text(article.body_markdown).encode("utf-8"),
            kind="body_markdown",
            content_type="text/markdown",
        )
        updated = list(spooled_objects)
        body_html_index = next((i for i, obj in enumerate(updated) if obj.kind == "body_html"), -1)
        updated.insert(body_html_index + 1, markdown_manifest)
        spooled_objects = tuple(updated)
    return spooled_objects, aliases, names, article.body_markdown


def _verified_sudyfile_titles(
    article: ArticleDocument,
    objects: tuple[LocalObjectManifest, ...],
    names: dict[str, str],
) -> dict[str, str]:
    """Map exact source URLs to unique, resolved filenames from spooled assets."""
    base = article.source_page_url or article.url
    digests_by_url: dict[str, set[str]] = {}
    digests_by_name: dict[str, set[str]] = {}
    for obj in objects:
        if obj.kind != "asset":
            continue
        if obj.source_url and (target := normalize_url(obj.source_url, base)):
            digests_by_url.setdefault(target, set()).add(obj.sha256)
        if obj.filename:
            digests_by_name.setdefault(obj.filename.casefold(), set()).add(obj.sha256)

    verified = {}
    for obj in objects:
        name = names.get(obj.sha256)
        if (
            obj.kind == "asset"
            and obj.source_url
            and name
            and obj.filename == name
            and digests_by_url.get(normalize_url(obj.source_url, base)) == {obj.sha256}
            and digests_by_name.get(name.casefold()) == {obj.sha256}
        ):
            verified[normalize_url(obj.source_url, base)] = name
    return verified


def _apply_verified_sudyfile_body_links(
    article: ArticleDocument,
    objects: tuple[LocalObjectManifest, ...],
    names: dict[str, str],
) -> tuple[ArticleDocument, tuple[LocalObjectManifest, ...]]:
    if not article.body_html or "sudyfile-attr" not in article.body_html or not names:
        return article, objects
    verified = _verified_sudyfile_titles(article, objects, names)
    if not verified:
        return article, objects

    from ..markdown import html_to_markdown, image_source_hash, image_source_urls

    base = article.source_page_url or article.url
    image_sources = {
        image_source_hash(url): url for url in image_source_urls(article.body_html, base_url=base)
    }
    options = {
        "base_url": base,
        "image_sources": image_sources,
        "strict_image_sources": True,
    }
    baseline = html_to_markdown(article.body_html, **options)
    if baseline != article.body_markdown:
        return article, objects
    body_markdown = html_to_markdown(
        article.body_html,
        **options,
        verified_attachment_titles=verified,
    )
    if body_markdown == article.body_markdown:
        return article, objects

    return replace(article, body_markdown=body_markdown), objects


def spool_publication(
    article: ArticleDocument,
    data_dir: str | Path,
    *,
    asset_paths: dict[str, LocalObjectInput] | None,
    observed_at: str | date | datetime | None = None,
    previously_published: Callable[[], set[tuple[str, int]]] | None = None,
    defer_large_attachment: Callable[[str], None] | None = None,
) -> tuple[IngestionPublication, tuple[LocalObjectManifest, ...]]:
    """Keep verified alternate links on the revision, not on the shared file."""
    objects, aliases, _, body_markdown = _spool_snapshot(
        article, data_dir, asset_paths, previously_published, defer_large_attachment
    )
    if body_markdown != article.body_markdown:
        article = replace(article, body_markdown=body_markdown)
    if aliases or "attachmentAliases" in article.raw_metadata:
        metadata = article.raw_metadata.copy()
        metadata.pop("attachmentAliases", None)
        if aliases:
            metadata["attachmentAliases"] = aliases
        article = replace(article, raw_metadata=metadata)
    publication = build_publication(
        article, objects=[wire_manifest(item) for item in objects], observed_at=observed_at
    )
    return publication, objects


def _wire_json(value: PublicationItem | PublicationSourceDescriptor) -> str:
    return canonical_json(value.model_dump(by_alias=True, mode="json", exclude_none=True))


def _portable_manifests(raw: str) -> str:
    """Ignore only the root of managed blobs when comparing immutable events."""
    objects = json.loads(raw)
    if not isinstance(objects, list):
        raise ValueError("invalid object manifests")
    for obj in objects:
        key = blob_key(Path(obj["local_path"]))
        if key is not None:
            obj["local_path"] = str(key)
    return canonical_json(objects)


def _same_acknowledged_assets(previous: str, current: str, data_dir: Path) -> bool:
    """Recognize a corrected archive suffix without changing a delivered event."""
    before = json.loads(_portable_manifests(previous))
    after = json.loads(_portable_manifests(current))
    if len(before) != len(after):
        return False
    for old, new in zip(before, after, strict=True):
        if canonical_json(old) == canonical_json(new):
            continue
        keys = (Path(old.pop("local_path")), Path(new.pop("local_path")))
        if canonical_json(old) != canonical_json(new) or old["kind"] != "asset":
            return False
        digest, size = old["sha256"], old["size"]
        for key in keys:
            if key.parts[:1] != ("assets",) or blob_key(key) != key or key.stem != digest:
                return False
            path = archive_file(data_dir, str(key), "assets")
            try:
                if path is None or _sha256_file(path)[:2] != (digest, size):
                    return False
            except OSError:
                return False
    return True


class IngestionOutbox:
    """Durable immutable revision events and deterministic batch construction."""

    def __init__(self, database: Database, *, defer_new_large_attachments: bool = False) -> None:
        self.database = database
        self.defer_new_large_attachments = defer_new_large_attachments
        self.deferred_large_attachments: set[tuple[str, str]] = set()

    @staticmethod
    def _ensure_ingestion_source(source: PublicationSourceDescriptor) -> None:
        if source.discovery_only:
            raise ValueError("discovery-only source cannot enqueue publications")

    @staticmethod
    def event_id(publication: PublicationItem) -> str:
        value = f"{publication.source_id}\n{publication.canonical_url}\n{publication.revision_hash}"
        return hashlib.sha256(value.encode("utf-8")).hexdigest()

    def existing_source(
        self, session: Session, publication: PublicationItem
    ) -> PublicationSourceDescriptor | None:
        """Recover the original descriptor when replaying after an account rename."""
        event = session.get(SyncOutbox, self.event_id(publication))
        return self._source(event) if event is not None else None

    def enqueue_publication_in_session(
        self,
        session: Session,
        publication: PublicationItem,
        *,
        source: PublicationSourceDescriptor,
        local_objects: Iterable[LocalObjectManifest] = (),
        run_id: str | None = None,
        created_at: str | None = None,
    ) -> str:
        """Insert one immutable revision event and return its stable event id."""

        return self.enqueue_publication_in_session_with_status(
            session,
            publication,
            source=source,
            local_objects=local_objects,
            run_id=run_id,
            created_at=created_at,
        )[0]

    def enqueue_publication_in_session_with_status(
        self,
        session: Session,
        publication: PublicationItem,
        *,
        source: PublicationSourceDescriptor,
        local_objects: Iterable[LocalObjectManifest] = (),
        run_id: str | None = None,
        created_at: str | None = None,
        asset_archive: Path | None = None,
    ) -> tuple[str, bool]:
        """Return the event id and whether the caller's transaction added it."""

        if source.id != publication.source_id:
            raise ValueError("source descriptor does not match publication sourceId")
        self._ensure_ingestion_source(source)
        payload_json = _wire_json(publication)
        payload_sha256 = hashlib.sha256(payload_json.encode("utf-8")).hexdigest()
        manifests = tuple(local_objects)
        if isinstance(publication, IngestionPublication):
            wire_objects = [wire_manifest(manifest) for manifest in manifests]
            if wire_objects != publication.objects:
                raise ValueError("local object manifests do not match publication objects")
        elif isinstance(publication, TombstonePublication):
            if manifests:
                raise ValueError("tombstone publication cannot have local object manifests")
        else:
            raise TypeError(f"unsupported publication item: {type(publication).__name__}")
        object_manifest_json = canonical_json(
            [manifest.model_dump(mode="json") for manifest in manifests]
        )
        source_json = _wire_json(source)
        event_id = self.event_id(publication)
        # Several revisions can be observed within a second as documents arrive.
        # Keep the stored ordering and tie-breaker for already claimed batches.
        now = created_at or datetime.now().astimezone().isoformat(timespec="microseconds")
        if run_id is not None and session.get(SyncRun, run_id) is None:
            raise ValueError(f"sync run does not exist: {run_id}")
        existing = session.get(SyncOutbox, event_id)
        if existing is not None:
            try:
                existing_payload = json.loads(existing.payload_json)
                current_payload = json.loads(payload_json)
                existing_payload.pop("observedAt", None)
                current_payload.pop("observedAt", None)
                existing_payload_digest = hashlib.sha256(
                    existing.payload_json.encode("utf-8")
                ).hexdigest()
                same_objects = existing.object_manifest_json == object_manifest_json or (
                    _portable_manifests(existing.object_manifest_json)
                    == _portable_manifests(object_manifest_json)
                )
            except (TypeError, ValueError, AttributeError, KeyError) as exc:
                raise ValueError(f"invalid immutable outbox event: {event_id}") from exc
            if (
                existing.payload_sha256 != existing_payload_digest
                or existing_payload != current_payload
                or existing.source_json != source_json
            ):
                raise ValueError(f"immutable outbox event changed: {event_id}")
            if not same_objects and not (
                existing.status == "acked"
                and asset_archive is not None
                and _same_acknowledged_assets(
                    existing.object_manifest_json, object_manifest_json, asset_archive
                )
            ):
                raise ValueError(f"immutable outbox event changed: {event_id}")
            return event_id, False
        session.add(
            SyncOutbox(
                event_id=event_id,
                entity_key=f"{publication.source_id}:{publication.canonical_url}",
                revision_hash=publication.revision_hash,
                run_id=run_id,
                payload_json=payload_json,
                payload_sha256=payload_sha256,
                source_json=source_json,
                object_manifest_json=object_manifest_json,
                status="pending",
                attempts=0,
                created_at=now,
                updated_at=now,
            )
        )
        return event_id, True

    def enqueue_publication(
        self,
        publication: PublicationItem,
        *,
        source: PublicationSourceDescriptor,
        local_objects: Iterable[LocalObjectManifest] = (),
        run_id: str | None = None,
        created_at: str | None = None,
    ) -> str:
        return self.enqueue_publication_with_status(
            publication,
            source=source,
            local_objects=local_objects,
            run_id=run_id,
            created_at=created_at,
        )[0]

    def enqueue_publication_with_status(
        self,
        publication: PublicationItem,
        *,
        source: PublicationSourceDescriptor,
        local_objects: Iterable[LocalObjectManifest] = (),
        run_id: str | None = None,
        created_at: str | None = None,
    ) -> tuple[str, bool]:
        """Insert an event and report whether this call created its row."""

        with transaction(self.database) as session:
            return self.enqueue_publication_in_session_with_status(
                session,
                publication,
                source=source,
                local_objects=local_objects,
                run_id=run_id,
                created_at=created_at,
            )

    def delete_unbatched_discovery_only_events(self) -> int:
        """Delete legacy discovery-only events that were never batched.

        Once an event is assigned to a batch, it is part of the immutable
        batch audit trail and is deliberately left untouched.
        """

        with transaction(self.database) as session:
            rows = session.scalars(select(SyncOutbox).where(SyncOutbox.batch_id.is_(None))).all()
            deleted = 0
            for row in rows:
                if self._source(row).discovery_only:
                    session.delete(row)
                    deleted += 1
            return deleted

    def enqueue_article(
        self,
        article: ArticleDocument,
        data_dir: str | Path,
        *,
        source: PublicationSourceDescriptor,
        asset_paths: dict[str, LocalObjectInput] | None = None,
        run_id: str | None = None,
        observed_at: str | date | datetime | None = None,
    ) -> str:
        return self.enqueue_article_with_status(
            article,
            data_dir,
            source=source,
            asset_paths=asset_paths,
            run_id=run_id,
            observed_at=observed_at,
        )[0]

    def enqueue_article_with_status(
        self,
        article: ArticleDocument,
        data_dir: str | Path,
        *,
        source: PublicationSourceDescriptor,
        asset_paths: dict[str, LocalObjectInput] | None = None,
        run_id: str | None = None,
        observed_at: str | date | datetime | None = None,
    ) -> tuple[str, bool]:
        """Snapshot an article and report whether its immutable event was new."""

        self._ensure_ingestion_source(source)
        publication, local_objects = self.spool_article(
            article, data_dir, asset_paths=asset_paths, observed_at=observed_at
        )
        with transaction(self.database) as session:
            return self.enqueue_publication_in_session_with_status(
                session,
                publication,
                source=source,
                local_objects=local_objects,
                run_id=run_id,
                asset_archive=Path(data_dir),
            )

    def spool_article(
        self,
        article: ArticleDocument,
        data_dir: str | Path,
        *,
        asset_paths: dict[str, LocalObjectInput] | None,
        observed_at: str | date | datetime | None = None,
    ) -> tuple[IngestionPublication, tuple[LocalObjectManifest, ...]]:
        def defer_attachment(url: str) -> None:
            self.deferred_large_attachments.add((article.url, url))

        return spool_publication(
            article,
            data_dir,
            asset_paths=asset_paths,
            observed_at=observed_at,
            previously_published=lambda: self._published_large_assets(
                article.source_id, article.url
            ),
            defer_large_attachment=defer_attachment if self.defer_new_large_attachments else None,
        )

    def _published_large_assets(
        self, source_id: str, article_url: str, *, session: Session | None = None
    ) -> set[tuple[str, int]]:
        """Preserve only exact objects from the most recent verified local acknowledgement."""
        with (
            self.database.session_factory() if session is None else nullcontext(session)
        ) as session:
            # Filter the small item metadata before looking up outbox rows.
            # The outer join keeps SQLite from starting with the outbox status
            # index and reading every acknowledged event's JSON row.
            rows = session.execute(
                select(SyncOutbox.event_id, SyncBatchItem.batch_id, SyncBatchItem.revision_hash)
                .select_from(SyncBatchItem)
                .outerjoin(
                    SyncOutbox,
                    (SyncOutbox.event_id == SyncBatchItem.item_key)
                    & (SyncOutbox.batch_id == SyncBatchItem.batch_id)
                    & (SyncOutbox.revision_hash == SyncBatchItem.revision_hash)
                    & (SyncOutbox.entity_key == f"{source_id}:{article_url}")
                    & (SyncOutbox.status == "acked"),
                )
                .where(
                    SyncBatchItem.source_id == source_id,
                    SyncBatchItem.canonical_url == article_url,
                    SyncBatchItem.status == "acked",
                )
                .order_by(SyncOutbox.created_at.desc(), SyncOutbox.event_id)
            ).yield_per(16)
            latest_revision = None
            for event_id, batch_id, revision_hash in rows:
                if event_id is None:
                    continue
                batch = session.get(SyncBatch, batch_id)
                if batch is None:
                    return set()
                try:
                    receipt = IngestionBatchResponse.model_validate_json(batch.response_json or "")
                except ValueError:
                    return set()
                if (receipt.batch_id, receipt.client_run_id, receipt.payload_digest) != (
                    batch.id,
                    batch.client_run_id,
                    batch.payload_sha256,
                ):
                    return set()
                result = next(
                    (
                        item
                        for item in receipt.results
                        if item.source_id == source_id
                        and item.canonical_url == article_url
                        and item.revision_hash == revision_hash
                    ),
                    None,
                )
                if result is None or not result.publication_id or not result.revision_id:
                    return set()
                revision = (result.publication_id, result.revision_id)
                if latest_revision is None:
                    latest_revision = revision
                # An unchanged response can describe a different stored revision
                # while echoing the requested hash. Only use a delivery receipt.
                if revision != latest_revision or result.status not in {"created", "updated"}:
                    continue
                event = session.get(SyncOutbox, event_id)
                if event is None:
                    return set()
                publication = self._publication(event)
                if not isinstance(publication, IngestionPublication):
                    return set()
                return {
                    (obj.sha256, obj.size)
                    for obj in publication.objects
                    if obj.kind == "asset"
                    and obj.size > min(MAX_ARCHIVED_VIDEO_BYTES, MAX_INLINE_OBJECT_SIZE)
                }
        return set()

    def _has_new_large_attachments(self, session: Session, publication: PublicationItem) -> bool:
        if not isinstance(publication, IngestionPublication):
            return False
        large_assets = {
            (obj.sha256, obj.size)
            for obj in publication.objects
            if obj.kind == "asset" and obj.size > MAX_INLINE_OBJECT_SIZE
        }
        if not large_assets:
            return False
        try:
            published = self._published_large_assets(
                publication.source_id, publication.canonical_url, session=session
            )
        except ValueError:
            return True
        return not large_assets.issubset(published)

    def batch_has_new_large_attachments(self, batch: IngestionBatch) -> bool:
        with self.database.session_factory() as session:
            return any(
                self._has_new_large_attachments(session, publication) for publication in batch.items
            )

    @staticmethod
    def _publication(row: SyncOutbox) -> PublicationItem:
        if hashlib.sha256(row.payload_json.encode("utf-8")).hexdigest() != row.payload_sha256:
            raise ValueError(f"outbox payload hash mismatch: {row.event_id}")
        value = json.loads(row.payload_json)
        if isinstance(value, dict) and value.get("tombstone") is True:
            parsed: PublicationItem = TombstonePublication.model_validate(value)
        else:
            parsed = IngestionPublication.model_validate(value)
        if parsed.revision_hash != row.revision_hash:
            raise ValueError(f"outbox revision hash mismatch: {row.event_id}")
        return parsed

    def failed_backlog_count(self) -> int:
        """Count all terminal events retained for health reporting and repair."""

        with self.database.session_factory() as session:
            return (
                session.scalar(
                    select(func.count())
                    .select_from(SyncOutbox)
                    .where(SyncOutbox.status == "failed")
                )
                or 0
            )

    def failed_event_count(self) -> int:
        """Count terminal events rejected before they could join a batch."""

        with self.database.session_factory() as session:
            return (
                session.scalar(
                    select(func.count())
                    .select_from(SyncOutbox)
                    .where(
                        SyncOutbox.status == "failed",
                        SyncOutbox.batch_id.is_(None),
                        SyncOutbox.last_error.in_(("invalid_event", "event_too_large")),
                    )
                )
                or 0
            )

    @staticmethod
    def _source(row: SyncOutbox) -> PublicationSourceDescriptor:
        return PublicationSourceDescriptor.model_validate(json.loads(row.source_json))

    @staticmethod
    def _stored_batch_sources(row: SyncBatch) -> list[PublicationSourceDescriptor]:
        return [
            PublicationSourceDescriptor.model_validate(value)
            for value in json.loads(row.sources_json)
        ]

    def _rebuild_batch(self, batch: SyncBatch, rows: list[SyncOutbox]) -> IngestionBatch:
        rebuilt = build_ingestion_batch(
            [self._publication(row) for row in rows],
            sources=self._stored_batch_sources(batch),
            client_run_id=batch.client_run_id,
            batch_id=batch.id,
            observed_at=batch.observed_at,
            producer_version=batch.producer_version,
            missing_only=batch.revision_policy == "missingOnly",
        )
        if rebuilt.payload_sha256() != batch.payload_sha256:
            raise ValueError(f"immutable batch payload changed: {batch.id}")
        return rebuilt

    def pending_batches(self) -> list[SyncBatch]:
        """Return batches that need delivery, oldest first."""

        with self.database.session_factory() as session:
            return session.scalars(
                select(SyncBatch)
                .where(SyncBatch.status.in_(("pending", "uploading")))
                .order_by(SyncBatch.created_at, SyncBatch.id)
            ).all()

    def batch_objects(
        self,
        batch_id: str,
        *,
        item_keys: Iterable[str] | None = None,
    ) -> tuple[LocalObjectManifest, ...]:
        """Load immutable manifests, optionally only for selected item keys."""

        return tuple(
            entry.manifest for entry in self.batch_object_entries(batch_id, item_keys=item_keys)
        )

    def batch_object_entries(
        self,
        batch_id: str,
        *,
        item_keys: Iterable[str] | None = None,
    ) -> tuple[BatchObject, ...]:
        """Keep each manifest's owner in memory without changing the stored spool format."""

        with self.database.session_factory() as session:
            if item_keys is None:
                item_query = select(SyncBatchItem.item_key).where(
                    SyncBatchItem.batch_id == batch_id
                )
                event_ids = set(session.scalars(item_query).all())
            else:
                event_ids = set(item_keys)
                if not event_ids:
                    return ()
            if not event_ids:
                return ()
            rows = session.execute(
                select(SyncOutbox.event_id, SyncOutbox.object_manifest_json)
                .where(
                    SyncOutbox.batch_id == batch_id,
                    SyncOutbox.event_id.in_(event_ids),
                )
                .order_by(SyncOutbox.created_at, SyncOutbox.event_id)
            ).all()
            entries: list[BatchObject] = []
            for item_key, raw in rows:
                values = json.loads(raw)
                if not isinstance(values, list):
                    raise ValueError(f"invalid object manifest for outbox event: {item_key}")
                entries.extend(
                    BatchObject(item_key, LocalObjectManifest.model_validate(value))
                    for value in values
                )
            return tuple(entries)

    def batch_item_keys(
        self,
        batch_id: str,
        identities: Iterable[tuple[str, str, str]],
    ) -> set[str]:
        """Resolve server item identities to immutable local event keys."""

        requested = set(identities)
        if not requested:
            return set()
        with self.database.session_factory() as session:
            rows = session.scalars(
                select(SyncBatchItem).where(SyncBatchItem.batch_id == batch_id)
            ).all()
            resolved = {
                (row.source_id, row.canonical_url, row.revision_hash): row.item_key for row in rows
            }
        if not requested.issubset(resolved):
            raise ValueError("batch item identity does not match persisted items")
        return {resolved[identity] for identity in requested}

    def mark_batch_results(
        self,
        batch_id: str,
        *,
        accepted_identities: Iterable[tuple[str, str, str]],
        rejected_identities: Iterable[tuple[str, str, str]],
        response_json: str,
    ) -> str:
        """Persist per-item outcomes after the server accepted the batch.

        The server response identifies items by source, canonical URL, and
        revision hash.  Rejected item descriptions are deliberately reduced
        to ``server_rejected`` so an arbitrary response body cannot become
        durable local data.
        """

        accepted = set(accepted_identities)
        rejected = set(rejected_identities)
        if accepted & rejected:
            raise ValueError("an item cannot be both accepted and rejected")
        if not response_json:
            raise ValueError("batch response cannot be empty")
        now = datetime.now().astimezone().isoformat(timespec="seconds")
        with transaction(self.database) as session:
            batch = session.get(SyncBatch, batch_id)
            if batch is None:
                raise KeyError(batch_id)
            batch_items = session.scalars(
                select(SyncBatchItem)
                .where(SyncBatchItem.batch_id == batch_id)
                .order_by(SyncBatchItem.item_key)
            ).all()
            expected = {
                (item.source_id, item.canonical_url, item.revision_hash) for item in batch_items
            }
            if expected != accepted | rejected:
                raise ValueError("batch result membership does not match persisted items")
            for item in batch_items:
                row = session.get(SyncOutbox, item.item_key)
                if row is None:
                    raise ValueError(f"missing outbox event for batch item: {item.item_key}")
                identity = (item.source_id, item.canonical_url, item.revision_hash)
                if identity in accepted:
                    item.status = "acked"
                    item.error = None
                    row.status = "acked"
                    row.last_error = None
                else:
                    item.status = "rejected"
                    item.error = "server_rejected"
                    row.status = "failed"
                    row.last_error = "server_rejected"
                # The receipt belongs to the batch. Copying the entire results
                # array to each event makes a historical backfill quadratic in
                # batch size. The event already links to the immutable batch.
                row.response_json = None
                row.updated_at = now
            batch.status = "partial" if accepted and rejected else "failed" if rejected else "acked"
            batch.response_json = response_json
            batch.last_error = "server_rejected" if rejected else None
            batch.updated_at = now
            return batch.status

    def mark_batch_error(self, batch_id: str, error_code: str, *, detail: str = "") -> None:
        """Record a safe error code plus an optional sanitized response excerpt.

        ``detail`` is a flattened, length-bounded excerpt of a 4xx response
        body (already secret-redacted by the sync client); it is persisted as
        ``{"error": <code>, "detail": <excerpt>}`` in the batch's
        ``response_json`` column so a rejected batch can be diagnosed without
        replaying it.  Raw response bodies and URLs are never stored.
        """

        if not error_code or any(character.isspace() for character in error_code):
            raise ValueError("batch error must be a non-empty code without whitespace")
        excerpt = sanitize_error_detail(detail) if detail else ""
        now = datetime.now().astimezone().isoformat(timespec="seconds")
        with transaction(self.database) as session:
            batch = session.get(SyncBatch, batch_id)
            if batch is None:
                raise KeyError(batch_id)
            batch.last_error = error_code
            batch.attempts += 1
            batch.updated_at = now
            if excerpt:
                batch.response_json = canonical_json({"error": error_code, "detail": excerpt})
            for row in session.scalars(select(SyncOutbox).where(SyncOutbox.batch_id == batch_id)):
                row.last_error = error_code
                row.updated_at = now

    def isolate_image_source_conflict(self, batch: IngestionBatch, image_key: str) -> int:
        """Keep the failed batch for audit and persist its unaffected subset for replay."""
        affected = [
            isinstance(item, IngestionPublication) and image_key in item.image_sources
            for item in batch.items
        ]
        if not any(affected) or all(affected):
            return 0

        with transaction(self.database) as session:
            original = session.get(SyncBatch, batch.batch_id)
            if original is None or original.status != "uploading":
                raise ValueError("image source conflict requires an in-flight batch")
            members, rows = _unfinished_batch_events(session, original.id)
            if any(member.status != "uploading" for member in members) or any(
                row.status != "uploading" for row in rows
            ):
                raise ValueError("image source conflict requires in-flight batch items")
            if self._rebuild_batch(original, rows) != batch:
                raise ValueError("image source conflict does not match the immutable batch")
            by_key = {item.item_key: item for item in members}
            for row, item in zip(rows, batch.items, strict=True):
                prior = by_key[row.event_id]
                if (prior.source_id, prior.canonical_url, prior.revision_hash) != (
                    item.source_id,
                    item.canonical_url,
                    item.revision_hash,
                ):
                    raise ValueError("batch item and outbox identity mismatch")

            child_id = uuid.uuid4().hex
            child = batch.model_copy(
                update={
                    "batch_id": child_id,
                    "items": [
                        item
                        for item, conflict in zip(batch.items, affected, strict=True)
                        if not conflict
                    ],
                }
            )
            now = datetime.now().astimezone().isoformat(timespec="seconds")
            session.add(
                SyncBatch(
                    id=child_id,
                    run_id=original.run_id,
                    client_run_id=original.client_run_id,
                    sources_json=original.sources_json,
                    observed_at=original.observed_at,
                    payload_sha256=child.payload_sha256(),
                    protocol_version=original.protocol_version,
                    revision_policy=original.revision_policy,
                    producer_version=original.producer_version,
                    status="pending",
                    attempts=0,
                    created_at=now,
                    updated_at=now,
                )
            )
            original.status = "failed"
            original.last_error = "image_source_conflict"
            original.attempts += 1
            original.updated_at = now
            original.response_json = canonical_json(
                {"error": original.last_error, "retryBatchId": child_id}
            )
            for row, conflict in zip(rows, affected, strict=True):
                prior = by_key[row.event_id]
                row.updated_at = now
                if conflict:
                    prior.status = row.status = "failed"
                    prior.error = row.last_error = "image_source_conflict"
                else:
                    prior.status = "superseded"
                    row.batch_id = child_id
                    row.status = "batched"
                    row.last_error = row.response_json = row.next_attempt_at = row.locked_until = (
                        None
                    )
                    session.add(
                        SyncBatchItem(
                            batch_id=child_id,
                            item_key=row.event_id,
                            source_id=prior.source_id,
                            canonical_url=prior.canonical_url,
                            revision_hash=prior.revision_hash,
                            status="pending",
                        )
                    )
            return sum(affected)

    @staticmethod
    def _coalesce_pending_events(session: Session) -> int:
        """Supersede all but the newest pending event for each entity.

        Only the newest pending revision of an article is worth syncing: its
        content subsumes every older pending revision, and delivering an
        older revision after the newer one could roll the article back.
        Superseded events keep their immutable payload; only lifecycle
        metadata changes, mirroring the existing batch-supersede semantics.
        Tombstones share the identity key with body events, so a newest
        tombstone is kept (the deletion must be delivered) and only yields
        when an even newer body event exists.
        """

        # Keep ranking in SQLite: rebuilt archives can contain more stale
        # revisions than SQLite permits bound parameters in an IN list.
        ranked = (
            select(
                SyncOutbox.event_id,
                func.row_number()
                .over(
                    partition_by=SyncOutbox.entity_key,
                    order_by=(SyncOutbox.created_at.desc(), SyncOutbox.event_id.desc()),
                )
                .label("revision_rank"),
            )
            .where(
                SyncOutbox.status == "pending",
                SyncOutbox.batch_id.is_(None),
            )
            .subquery()
        )
        result = session.execute(
            update(SyncOutbox)
            .where(
                SyncOutbox.event_id.in_(select(ranked.c.event_id).where(ranked.c.revision_rank > 1))
            )
            .values(
                status="superseded",
                last_error="coalesced_by_newer",
                updated_at=datetime.now().astimezone().isoformat(timespec="seconds"),
            )
            .execution_options(synchronize_session=False)
        )
        return result.rowcount

    def build_batch(
        self,
        *,
        run_id: str,
        batch_id: str,
        producer_version: str,
        observed_at: str | date | datetime,
        limit: int = 50,
        max_payload_bytes: int = DEFAULT_MAX_BATCH_BYTES,
        missing_only: bool = False,
        additional_sources: Iterable[PublicationSourceDescriptor] = (),
        deferred_large_events: set[str] | None = None,
    ) -> IngestionBatch | None:
        """Claim pending events and persist their exact immutable batch body."""

        if limit < 1:
            raise ValueError("batch limit must be positive")
        if limit > MAX_PUBLICATION_BATCH_ITEMS:
            raise ValueError(f"batch limit must be between 1 and {MAX_PUBLICATION_BATCH_ITEMS}")
        if max_payload_bytes < 1:
            raise ValueError("max payload bytes must be positive")
        if max_payload_bytes > DEFAULT_MAX_BATCH_BYTES:
            raise ValueError(f"max payload bytes cannot exceed {DEFAULT_MAX_BATCH_BYTES}")
        with transaction(self.database) as session:
            existing = session.get(SyncBatch, batch_id)
            if existing is not None:
                # Rebuild must use the exact claim-time ordering (fresh-first):
                # the persisted payload hash covers the item sequence, so a
                # different order would fail the immutability check below.
                rows = list(
                    session.scalars(
                        select(SyncOutbox)
                        .where(SyncOutbox.batch_id == batch_id)
                        .order_by(SyncOutbox.created_at.desc(), SyncOutbox.event_id)
                    ).all()
                )
                return self._rebuild_batch(existing, rows)

            def assemble(
                items: list[PublicationItem], descriptors: list[PublicationSourceDescriptor]
            ) -> IngestionBatch:
                return build_ingestion_batch(
                    items,
                    sources=descriptors,
                    client_run_id=run_id,
                    batch_id=batch_id,
                    observed_at=observed_at,
                    producer_version=producer_version,
                    missing_only=missing_only,
                )

            self._coalesce_pending_events(session)
            rows: list[SyncOutbox] = []
            publications: list[PublicationItem] = []
            sources: dict[str, PublicationSourceDescriptor] = {}
            payload_size = 0
            # A full page of invalid events is not an empty queue. Continue
            # until a usable batch is assembled or no pending events remain.
            while not rows:
                candidates = (
                    select(SyncOutbox)
                    .where(SyncOutbox.status == "pending", SyncOutbox.batch_id.is_(None))
                    .order_by(SyncOutbox.created_at.desc(), SyncOutbox.event_id)
                    .limit(limit)
                )
                if deferred_large_events:
                    # One bound JSON value keeps long deferred queues below
                    # SQLite's variable limit and allows other work to proceed.
                    excluded = func.json_each(canonical_json(sorted(deferred_large_events)))
                    candidates = candidates.where(
                        SyncOutbox.event_id.not_in(select(excluded.column_valued("value")))
                    )
                candidate_rows = session.scalars(candidates).all()
                if not candidate_rows:
                    return None
                for candidate in candidate_rows:
                    try:
                        publication = self._publication(candidate)
                        source = self._source(candidate)
                        self._ensure_ingestion_source(source)
                        if source.id != publication.source_id:
                            raise ValueError("outbox source does not match publication")
                    except ValueError:
                        # Keep immutable payloads for diagnosis; retire only
                        # the invalid event, without accepting an old schema.
                        candidate.status = "failed"
                        candidate.last_error = "invalid_event"
                        candidate.updated_at = (
                            datetime.now().astimezone().isoformat(timespec="seconds")
                        )
                        continue
                    if deferred_large_events is not None and self._has_new_large_attachments(
                        session, publication
                    ):
                        deferred_large_events.add(candidate.event_id)
                        continue
                    previous = sources.get(source.id)
                    if previous is not None and previous != source:
                        # Different snapshots of one source need separate immutable batches.
                        break
                    if not rows:
                        # The first item accounts for the complete envelope and both arrays.
                        next_size = len(assemble([publication], [source]).payload_bytes())
                    else:
                        # Each additional array element contributes one comma and its UTF-8 bytes.
                        next_size = payload_size + 1 + len(_wire_json(publication).encode("utf-8"))
                        if previous is None:
                            next_size += 1 + len(_wire_json(source).encode("utf-8"))
                    if next_size > max_payload_bytes:
                        # A healthy item can now sort before an oversized one
                        # in the same second. Retire the latter only when it
                        # cannot fit even as the sole item in a fresh batch.
                        if (
                            not rows
                            or len(assemble([publication], [source]).payload_bytes())
                            > max_payload_bytes
                        ):
                            candidate.status = "failed"
                            candidate.last_error = "event_too_large"
                            candidate.updated_at = (
                                datetime.now().astimezone().isoformat(timespec="seconds")
                            )
                            continue
                        break
                    rows.append(candidate)
                    publications.append(publication)
                    sources[source.id] = source
                    payload_size = next_size
                session.flush()

            # The source directory can include accounts without an article. Add
            # descriptors only after budgeting real publications. A full batch
            # or a different event snapshot must never displace an event.
            for extra in additional_sources:
                if len(sources) >= MAX_PUBLICATION_BATCH_SOURCES:
                    break
                if extra.id in sources:
                    continue
                self._ensure_ingestion_source(extra)
                size = 1 + len(_wire_json(extra).encode("utf-8"))
                if payload_size + size <= max_payload_bytes:
                    sources[extra.id] = extra
                    payload_size += size
            batch = assemble(publications, [sources[key] for key in sorted(sources)])
            payload = batch.payload_bytes()
            if len(payload) != payload_size:
                raise ValueError("encoded batch length differs from the claim budget")
            now = datetime.now().astimezone().isoformat(timespec="seconds")
            session.add(
                SyncBatch(
                    id=batch_id,
                    run_id=run_id if session.get(SyncRun, run_id) is not None else None,
                    client_run_id=run_id,
                    sources_json=canonical_json(batch.payload_dict()["sources"]),
                    observed_at=batch.observed_at,
                    payload_sha256=hashlib.sha256(payload).hexdigest(),
                    protocol_version=INGESTION_PROTOCOL_VERSION,
                    revision_policy="missingOnly" if missing_only else "observedAt",
                    producer_version=producer_version,
                    status="pending",
                    attempts=0,
                    created_at=now,
                    updated_at=now,
                )
            )
            for row, publication in zip(rows, publications, strict=True):
                row.batch_id = batch_id
                row.status = "batched"
                row.updated_at = now
                session.add(
                    SyncBatchItem(
                        batch_id=batch_id,
                        item_key=row.event_id,
                        source_id=publication.source_id,
                        canonical_url=publication.canonical_url,
                        revision_hash=publication.revision_hash,
                        status="pending",
                    )
                )
            return batch

    def recover_oversized_batch(self, batch_id: str) -> int:
        """Release an oversized in-flight batch back to the pending outbox.

        The original batch and item rows remain as an immutable audit record.
        Only a pending, uploading, or failed batch whose item rows are all
        still unfinished can be released.  A superseded batch cannot be
        released twice, and completed or partially completed batches are
        never rewritten.
        """

        recoverable_batch_statuses = {"failed", "uploading", "pending"}
        with transaction(self.database) as session:
            batch = session.get(SyncBatch, batch_id)
            if batch is None:
                raise KeyError(batch_id)
            if batch.status not in recoverable_batch_statuses:
                raise ValueError(f"batch status cannot be recovered: {batch.status}")

            item_count = session.scalar(
                select(func.count())
                .select_from(SyncBatchItem)
                .where(SyncBatchItem.batch_id == batch_id)
            )
            if item_count is None or item_count <= MAX_PUBLICATION_BATCH_ITEMS:
                raise ValueError(
                    "batch is not oversized: "
                    f"{item_count} items (maximum {MAX_PUBLICATION_BATCH_ITEMS})"
                )

            batch_items, outbox_rows = _release_batch_events(
                session,
                batch,
                error="oversized_batch_superseded",
            )

            outbox_by_id = {row.event_id: row for row in outbox_rows}
            for item in batch_items:
                row = outbox_by_id[item.item_key]
                publication = self._publication(row)
                if (
                    row.revision_hash != item.revision_hash
                    or publication.source_id != item.source_id
                    or publication.canonical_url != item.canonical_url
                    or publication.revision_hash != item.revision_hash
                ):
                    raise ValueError("batch item and outbox identity mismatch")
            return len(outbox_rows)

    def requeue_failed_batches(
        self,
        *,
        errors: set[str],
        max_attempts: int = 5,
        force: bool = False,
    ) -> dict[str, int]:
        """Release events from locally-failed batches back to the pending outbox.

        Batches that failed for local reasons (e.g. ``immutable_object_changed``
        when the runner had no spool files) never reached the server, so their
        events can be redelivered safely: the server deduplicates by revision
        hash.  Batches the server itself rejected keep their terminal state.
        Batches whose delivery already failed ``max_attempts`` times stay
        terminal unless ``force`` is set.  The original batch and item rows
        remain as an immutable audit record.  A batch whose events have all
        moved to newer batches already is a stale audit record: it is retired
        as ``superseded`` and counted under ``skipped`` instead of aborting
        the run; any other integrity violation still raises.
        """

        if max_attempts < 1:
            raise ValueError("max attempts must be positive")
        result = {"batches": 0, "events": 0, "skipped": 0}
        with transaction(self.database) as session:
            query = select(SyncBatch).where(
                SyncBatch.status == "failed", SyncBatch.last_error.in_(errors)
            )
            if not force:
                query = query.where(SyncBatch.attempts < max_attempts)
            batches = session.scalars(query).all()
            for batch in batches:
                try:
                    _batch_items, outbox_rows = _release_batch_events(
                        session,
                        batch,
                        error=f"requeued_failed_batch:{batch.last_error}",
                    )
                except ValueError:
                    if not self._batch_events_redelivered(session, batch):
                        raise
                    # Stale audit record: every event was already released by
                    # an earlier recovery and lives under a newer batch, so
                    # there is nothing left to release.  Retire the batch
                    # instead of aborting the whole requeue run.
                    batch.status = "superseded"
                    batch.updated_at = datetime.now().astimezone().isoformat(timespec="seconds")
                    result["skipped"] += 1
                    continue
                result["batches"] += 1
                result["events"] += len(outbox_rows)
        return result

    @staticmethod
    def _batch_events_redelivered(session: Session, batch: SyncBatch) -> bool:
        """Every event of this batch survives in the outbox under other batches."""

        item_keys = list(
            session.scalars(
                select(SyncBatchItem.item_key).where(SyncBatchItem.batch_id == batch.id)
            ).all()
        )
        if not item_keys:
            return False
        rows = list(
            session.scalars(select(SyncOutbox).where(SyncOutbox.event_id.in_(item_keys))).all()
        )
        return len(rows) == len(item_keys) and all(row.batch_id != batch.id for row in rows)

    def mark_batch(self, batch_id: str, *, status: str, response_json: str = "") -> None:
        if status not in BATCH_STATUSES:
            raise ValueError(f"unknown batch status: {status}")
        now = datetime.now().astimezone().isoformat(timespec="seconds")
        with transaction(self.database) as session:
            batch = session.get(SyncBatch, batch_id)
            if batch is None:
                raise KeyError(batch_id)
            batch.status = status
            batch.response_json = response_json or None
            if status == "acked":
                batch.last_error = None
            batch.updated_at = now
            for row in session.scalars(select(SyncOutbox).where(SyncOutbox.batch_id == batch_id)):
                row.status = status
                row.response_json = response_json or None
                if status == "acked":
                    row.last_error = None
                row.updated_at = now
            for row in session.scalars(
                select(SyncBatchItem).where(SyncBatchItem.batch_id == batch_id)
            ):
                row.status = status


__all__ = [
    "DEFAULT_MAX_BATCH_BYTES",
    "IngestionOutbox",
    "spool_article_objects",
    "spool_publication",
    "spool_bytes",
    "spool_file",
    "wire_manifest",
]
