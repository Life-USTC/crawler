"""Read-only storage inventory for large public document originals."""

from collections import Counter
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from typing import Any

from sqlalchemy import select

from ..archive_paths import archive_file
from ..canonicalize import DOCUMENT_HEADER_BYTES, document_download_file_error
from ..db import Database
from ..db.assets import PublicAsset, public_article_assets
from ..db.models import Article, Source
from .models import MAX_INLINE_OBJECT_SIZE, MAX_OBJECT_SIZE, UPLOAD_CHUNK_SIZE, LocalObjectManifest
from .outbox import large_video_file, spool_file


def _large_article_links(database: Database) -> Iterator[tuple[str, PublicAsset]]:
    after = ""
    while True:
        with database.session_factory() as session:
            articles = session.execute(
                select(Article.url, Article.source_page_url, Article.document_link_count)
                .join(Source, Source.id == Article.source_id)
                .where(Article.url > after, Source.discovery_only == 0)
                .order_by(Article.url)
                .limit(100)
            ).all()
            if not articles:
                return
            legacy_urls = {
                url
                for article_url, source_url, count in articles
                if count is None
                for url in (article_url, source_url)
                if url
            }
            tracked_urls = {url for url, _, count in articles if count}
            assets = public_article_assets(
                session, legacy_urls, tracked_urls, larger_than=MAX_INLINE_OBJECT_SIZE
            )
        for article_url, source_url, count in articles:
            tracked = count is not None
            owners = (article_url,) if tracked else dict.fromkeys((article_url, source_url))
            seen: set[str] = set()
            for owner in owners:
                for asset in assets.get((tracked, owner), ()):
                    if asset.url not in seen:
                        seen.add(asset.url)
                        yield article_url, asset
        after = articles[-1].url


def _verify_original(asset: PublicAsset, data_dir: Path) -> tuple[LocalObjectManifest | None, str]:
    mime = (asset.mime_type or "application/octet-stream").partition(";")[0].strip().lower()
    if mime.startswith(("video/", "audio/", "image/")):
        return None, "media"
    if asset.size > MAX_OBJECT_SIZE:
        return None, "above_object_limit"
    if not asset.sha256:
        return None, "missing_recorded_digest"
    if (path := archive_file(data_dir, asset.local_path, "assets")) is None:
        return None, "missing_or_unusable_original"
    try:
        size = path.stat().st_size
        if size != asset.size:
            return None, "size_mismatch"
        if large_video_file(path, size, mime, source_url=asset.url, filename=path.name):
            return None, "media"
        with path.open("rb") as file:
            head = file.read(DOCUMENT_HEADER_BYTES)
        if document_download_file_error(asset.url, path, head):
            return None, "invalid_document"
        if b"%PDF-" in head[:1024]:
            mime = "application/pdf"
        elif mime == "application/pdf":
            return None, "invalid_document"
        manifest = spool_file(path, kind="asset", content_type=mime, source_url=asset.url)
    except OSError:
        return None, "missing_or_unusable_original"
    except ValueError:
        return None, "invalid_original"
    if manifest.size != asset.size:
        return None, "size_mismatch"
    if manifest.sha256 != asset.sha256:
        return None, "digest_mismatch"
    return manifest, ""


def attachment_storage_report(db: Path, data_dir: Path, *, limit: int = 25) -> dict[str, Any]:
    """Estimate storage and upload parts from verified local files, by digest."""
    objects: dict[str, dict[str, Any]] = {}
    references = 0
    skipped: Counter[str] = Counter()
    skipped_examples = []
    checked: dict[PublicAsset, tuple[LocalObjectManifest | None, str]] = {}
    with closing(Database(db, create_schema=False, read_only=True)) as database:
        for article_url, asset in _large_article_links(database):
            if asset not in checked:
                checked[asset] = _verify_original(asset, data_dir)
            manifest, reason = checked[asset]
            if manifest is None:
                skipped[reason] += 1
                if len(skipped_examples) < limit:
                    skipped_examples.append(
                        {
                            "article_url": article_url,
                            "attachment_url": asset.url,
                            "recorded_bytes": asset.size,
                            "reason": reason,
                        }
                    )
                continue
            references += 1
            obj = objects.setdefault(
                manifest.sha256,
                {
                    "sha256": manifest.sha256,
                    "bytes": manifest.size,
                    "content_type": manifest.content_type,
                    "upload_parts": (manifest.size + UPLOAD_CHUNK_SIZE - 1) // UPLOAD_CHUNK_SIZE,
                    "article_url": article_url,
                    "attachment_url": asset.url,
                    "references": 0,
                },
            )
            obj["references"] += 1

    by_content_type: dict[str, dict[str, int]] = {}
    for obj in objects.values():
        totals = by_content_type.setdefault(obj["content_type"], {"objects": 0, "bytes": 0})
        totals["objects"] += 1
        totals["bytes"] += obj["bytes"]
    largest = sorted(objects.values(), key=lambda obj: (-obj["bytes"], obj["sha256"]))
    return {
        "read_only": True,
        "larger_than_bytes": MAX_INLINE_OBJECT_SIZE,
        "unique_originals": len(objects),
        "unique_original_bytes": sum(obj["bytes"] for obj in objects.values()),
        "upload_parts_if_all_missing": sum(obj["upload_parts"] for obj in objects.values()),
        "article_attachment_references": references,
        "by_content_type": by_content_type,
        "skipped_references": dict(skipped),
        "skipped_examples": skipped_examples,
        "largest_originals": largest[:limit],
    }
