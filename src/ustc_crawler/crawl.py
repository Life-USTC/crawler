from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
import uuid
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit
from xml.etree import ElementTree

from bs4 import BeautifulSoup

from .archive_paths import archive_file
from .canonicalize import (
    LARGE_VIDEO_SOURCE_ONLY,
    MAX_ARCHIVED_VIDEO_BYTES,
    archive_suffix,
    document_download_error,
    document_download_file_error,
    download_media_type,
    download_media_type_file,
    host_matches,
    is_video_asset,
    is_xml_media_type,
    looks_like_asset,
    looks_like_binary,
    normalize_url,
    video_file,
)
from .config import load_config
from .crawl_diagnostics import CrawlFailureDiagnostics
from .discover import discover_units, unit_sources
from .extract import (
    ZHC_SOURCE_ID,
    ZHCRollingListingItem,
    article_document_urls,
    extract_page,
    zhc_rolling_detail_matches,
    zhc_rolling_listing_items,
)
from .http import Fetcher
from .models import PageDocument, SourceConfig
from .routing import (
    SMILE_SOURCE_ID,
    is_shared_campus_upload_document,
    is_smile_word_form,
    source_id_for_url,
)
from .scoring import (
    MAX_URL_PRIORITY,
    MIN_ARTICLE_LINK_SIGNAL,
    _date_from_url,
    article_link_count,
    document_asset_url,
    is_obvious_low_value_url,
    score_page,
    url_priority,
)
from .store import Store, zhc_frontier_refresh_day
from .sync.models import MAX_OBJECT_SIZE, SHANGHAI
from .sync.outbox import IngestionOutbox


async def _remove_download(path: Path) -> None:
    task = asyncio.create_task(asyncio.to_thread(path.unlink, missing_ok=True))
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        await task
        raise


HTML_TYPES = {"text/html", "application/xhtml+xml", ""}
INCREMENTAL_PAGE_KINDS = {"news_listing", "feed", "news_article", "article"}

# Raw bodies below this size are mostly redirect stubs and empty shells whose
# digests collide across unrelated hosts; they never mark a page duplicate.
MIN_DUPLICATE_BODY_BYTES = 2048

# Articles carrying at least this much body text are also deduplicated by
# content hash within their source, catching the same article republished
# under multiple columns with distinct URLs and page chrome.
MIN_DEDUP_BODY_TEXT_CHARS = 200
SECONDARY_CRAWL_INTERVAL_SECONDS = 24 * 60 * 60
DISCOVERY_CRAWL_INTERVAL_SECONDS = 7 * SECONDARY_CRAWL_INTERVAL_SECONDS
type CrawlQueueItem = tuple[int, int, str, str, int, str]


def _attachment_slots(limit: int) -> int:
    """Reserve a quarter of the budget, leaving at least one request for discovery."""
    return max(1, limit // 4) if limit >= 2 else 0


def _strict_shared_upload_candidates(body_html: str, candidates: set[str]) -> set[str]:
    """Retain shared-host candidates only when the article has a literal safe href."""

    shared = {url for url in candidates if is_shared_campus_upload_document(url)}
    if not shared:
        return candidates
    if not body_html:
        return candidates.difference(shared)
    linked = {
        normalize_url(str(anchor["href"]))
        for anchor in BeautifulSoup(body_html, "html.parser").find_all("a", href=True)
        if is_shared_campus_upload_document(str(anchor["href"]))
    }
    return candidates.difference(shared) | shared.intersection(linked)


def _parse_since(value: str) -> datetime | None:
    """Normalize the --since CLI value to a timezone-aware datetime."""

    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.now().astimezone().tzinfo)
    return parsed


def _published_datetime(value: str) -> datetime | None:
    """Best-effort parse of an extracted publication timestamp."""

    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.now().astimezone().tzinfo)
    return parsed


def _is_after_since(published_at: str, since: datetime | None) -> bool:
    """Return True if published_at is missing, invalid, or not older than since."""

    if since is None:
        return True
    published = _published_datetime(published_at)
    if published is None:
        return True
    return published.date() >= since.date()


@dataclass(slots=True)
class CrawlOptions:
    config_path: str = "config/sources.yaml"
    db_path: str = "data/crawler.sqlite"
    data_dir: str = "data"
    units_path: str = "data/discovered_units.json"
    include_units: bool = False
    include_supplemental: bool = False
    max_pages: int = 0
    max_pages_per_source: int = 0
    max_depth: int = 0
    concurrency: int = 2
    delay: float = 1.0
    min_value_score: int = 16
    news_first: bool = True
    since: str = ""
    incremental: bool = False
    source_ids: list[str] = field(default_factory=list)
    failure_report: str = ""
    secondary_sources: int = 0
    defer_new_large_attachments: bool = False


def _decode(body: bytes, headers: dict[str, str]) -> str:
    content_type = headers.get("content-type", "")
    match = re.search(r"charset\s*=\s*['\"]?([\w-]+)", content_type, re.I)
    meta_match = re.search(rb"charset\s*=\s*['\"]?([\w-]+)", body[:8192], re.I)
    encodings = [
        meta_match.group(1).decode("ascii", errors="ignore") if meta_match else "",
        "utf-8",
        "gb18030",
        match.group(1) if match else "",
        "big5",
    ]
    candidates: list[tuple[tuple[int, int, int, int], str]] = []
    for index, encoding in enumerate(dict.fromkeys(filter(None, encodings))):
        try:
            text = body.decode(encoding)
        except (LookupError, UnicodeDecodeError):
            continue
        chinese = sum("\u4e00" <= char <= "\u9fff" for char in text)
        replacement = text.count("\ufffd")
        mojibake = text.count("Ã") + text.count("Â") + text.count("�")
        candidates.append(((chinese, -replacement, -mojibake, -index), text))
    if candidates:
        return max(candidates, key=lambda item: item[0])[1]
    return body.decode("utf-8", errors="replace")


def _decode_zhc_rolling(body: bytes, headers: dict[str, str]) -> str:
    # Match the UTF-8 title in the archived list and the detail. On short text,
    # the generic decoder's character count can prefer mojibake over valid UTF-8.
    try:
        return body.decode("utf-8-sig")
    except UnicodeDecodeError:
        return _decode(body, headers)


def _is_html(content_type: str, url: str, body: bytes) -> bool:
    if looks_like_binary(body):
        return False
    if content_type.partition(";")[0].strip().lower() in HTML_TYPES:
        return True
    if looks_like_asset(url):
        return False
    sample = body[:200].lstrip().lower()
    return sample.startswith(b"<!doctype html") or b"<html" in sample


def _is_xml(content_type: str, url: str) -> bool:
    path = urlsplit(url).path.lower()
    mime = content_type.partition(";")[0].strip().lower()
    if mime == "application/xhtml+xml" or mime.startswith("image/"):
        return False
    return (
        is_xml_media_type(mime)
        or path.endswith("sitemap.xml")
        or path.endswith(".rss")
        or path.endswith(".atom")
    )


def _xml_links(body: bytes, headers: dict[str, str], base_url: str) -> list[str]:
    values: list[str] = []
    try:
        # ElementTree rejects several legacy multi-byte XML declarations when
        # handed raw bytes on newer Python versions.  Decode using the same
        # charset selection used for HTML/RSS text first, then parse Unicode.
        root = ElementTree.fromstring(_decode(body, headers))
        for node in root.iter():
            if node.tag.rsplit("}", 1)[-1].lower() in {"loc", "link"} and node.text:
                values.append(node.text.strip())
    except (ElementTree.ParseError, ValueError, UnicodeError):
        values = re.findall(rb"<(?:loc|link)[^>]*>(.*?)</(?:loc|link)>", body, re.I | re.S)
        values = [_decode(value, headers).strip() for value in values]
    result: list[str] = []
    seen: set[str] = set()
    for value in values:
        target = normalize_url(value, base_url)
        if target and target not in seen:
            seen.add(target)
            result.append(target)
    return result


class AsyncCrawler:
    def __init__(self, options: CrawlOptions) -> None:
        self.options = options
        self.store = Store(options.db_path, options.data_dir)
        self.outbox = IngestionOutbox(
            self.store.database, defer_new_large_attachments=options.defer_new_large_attachments
        )
        self.configured_sources: dict[str, SourceConfig] = {}
        self.sources: dict[str, SourceConfig] = {}
        self.fetcher = Fetcher(
            delay=options.delay,
            spill_directory=Path(options.data_dir) / ".downloads",
            retain_large_videos=True,
        )
        self.queue: asyncio.PriorityQueue[CrawlQueueItem] = asyncio.PriorityQueue()
        self.enqueued: set[str] = set()
        self._queue_sequence = 0
        self._promoted_documents: Counter[str] = Counter()
        self.recovery_source: str | None = None
        self.recovery_documents: set[str] = set()
        self.source_counts: dict[str, int] = {}
        self.processed = 0
        self.articles = 0
        self.media = 0
        self.errors = 0
        self._counter_lock = asyncio.Lock()
        self.source_since: dict[str, datetime] = {}
        self._zhc_listing_items: dict[str, tuple[str, dict[str, ZHCRollingListingItem]]] = {}
        self._queued_zhc_refreshes: dict[str, ZHCRollingListingItem] = {}
        self.sync_run_id = uuid.uuid4().hex
        self.failure_diagnostics = CrawlFailureDiagnostics(self.sync_run_id, options.failure_report)
        self.sync_run_started = False
        # Unique stop sentinel: workers exit only after the queue has been
        # fully drained and one sentinel per worker is delivered, so idle
        # workers survive quiet periods while slow pages discover new links.
        self._stop_item = (0, 0, "", "", -1, "")

    async def close(self) -> None:
        await self.fetcher.close()
        self.store.close()

    def prepare(self) -> None:
        secondary = self.options.secondary_sources
        if secondary and self.options.max_pages:
            secondary = min(secondary, self.options.max_pages)
        sources, directory_url = load_config(
            self.options.config_path,
            include_supplemental=self.options.include_supplemental or bool(secondary),
        )
        if self.options.include_units or secondary:
            units_file = Path(self.options.units_path)
            if not units_file.exists():
                discover_units(directory_url, units_file)
            sources.extend(unit_sources(units_file))
        eligible_sources = {
            source.id: source
            for source in sources
            if not source.discovery_only or self.options.include_supplemental or secondary
        }
        selected = set(self.options.source_ids) if self.options.source_ids else set()
        self.configured_sources = eligible_sources
        if secondary:
            primary, _ = load_config(self.options.config_path)
            primary_ids = {source.id for source in primary if not source.discovery_only}
            secondary_ids = eligible_sources.keys() - primary_ids
            now = int(time.time())
            owners = {}
            for source in eligible_sources.values():
                if source.id in primary_ids:
                    continue
                for seed in source.seed_urls:
                    if not seed:
                        continue
                    url = normalize_url(seed)
                    if self._source_for_url(url) == source:
                        owners[url] = source.id

            attempts = self.store.last_seed_attempts(owners)
            pending = self.store.pending_listing_attempts(secondary_ids)
            ready_since = {}
            for source_id in attempts.keys() | pending.keys():
                last_due_check = min(attempts.get(source_id, now), pending.get(source_id, now))
                interval = (
                    DISCOVERY_CRAWL_INTERVAL_SECONDS
                    if eligible_sources[source_id].discovery_only
                    else SECONDARY_CRAWL_INTERVAL_SECONDS
                )
                if last_due_check + interval <= now:
                    ready_since[source_id] = last_due_check + interval

            visited = self.store.recent_secondary_page_attempts(
                set(ready_since), now - DISCOVERY_CRAWL_INTERVAL_SECONDS
            )
            # Old pending listings keep a source eligible, even when another
            # page from that source already used a recent crawl opportunity.
            due = sorted(
                (max(attempts.get(source_id, 0), visited.get(source_id, 0)), source_id)
                for source_id in ready_since
            )
            normal = [source_id for _, source_id in due[:secondary]]
            candidates = secondary_ids.difference(normal[: secondary - 1])
            if recovery := self._secondary_document_recovery(candidates):
                source_id, urls, waiting_since = recovery
                next_normal_wait = float("inf")
                if due:
                    last_visit, next_source = due[0]
                    next_normal_wait = max(last_visit, ready_since[next_source])
                # With one slot, compare recovery with the next normal source,
                # taking into account when that source last used a request.
                if secondary > 1 or waiting_since < next_normal_wait:
                    self.recovery_source = source_id
                    self.recovery_documents = urls
                    normal = [*normal[: secondary - 1], source_id]
            self.sources = {source_id: eligible_sources[source_id] for source_id in normal}
            if not self.sources:
                return
        else:
            self.sources = {
                source_id: source
                for source_id, source in eligible_sources.items()
                if not selected or source_id in selected
            }
        source_config_revision = hashlib.sha256(
            json.dumps(
                [
                    {
                        "id": source.id,
                        "name": source.name,
                        "organization_level": source.organization_level,
                        "allowed_hosts": sorted(source.allowed_hosts),
                        "blocked_hosts": sorted(source.blocked_hosts),
                        "seed_urls": sorted(source.seed_urls),
                        "aliases": sorted(source.aliases),
                        "discovery_only": source.discovery_only,
                        "max_images_per_page": source.max_images_per_page,
                    }
                    for source in sorted(self.configured_sources.values(), key=lambda item: item.id)
                ],
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()
        self.store.start_sync_run(
            self.sync_run_id,
            mode="incremental" if self.options.incremental else "full",
            source_config_revision=source_config_revision,
            digest=source_config_revision,
        )
        self.sync_run_started = True
        self.store.add_sources(self.configured_sources.values())
        if self.options.incremental:
            self.source_since = self.store.source_newest_dates(set(self.sources.keys()))
            source_seeds = {
                source.id: {normalize_url(seed) for seed in source.seed_urls if seed}
                for source in self.sources.values()
                if source.id != self.recovery_source
            }
            self.store.reset_seeds_and_listings(source_seeds)
        self.store.reset_processing()
        self.store.filter_frontier(self.options.min_value_score)
        for source in self.sources.values():
            if source.id == self.recovery_source:
                continue
            for seed in source.seed_urls:
                if seed:
                    # A newly added source must get one fair turn before the
                    # legacy frontier's thousands of article URLs. Its own
                    # links will then receive normal news/resource priority.
                    seed_priority = max(500, url_priority(seed, source.id))
                    self.store.enqueue(seed, source.id, 0, "", seed_priority)
                    parts = urlsplit(seed)
                    for sitemap_path in ("/sitemap.xml", "/wp-sitemap.xml"):
                        sitemap = f"{parts.scheme}://{parts.netloc}{sitemap_path}"
                        self.store.enqueue(sitemap, source.id, 0, seed, seed_priority + 80)

    def _secondary_document_recovery(
        self, source_ids: set[str]
    ) -> tuple[str, set[str], int] | None:
        source_ids = {
            source_id
            for source_id in source_ids
            if not self.configured_sources[source_id].discovery_only
        }
        queued: dict[str, list[tuple[int, str]]] = {}
        for row in self.store.pending_public_documents(source_ids):
            url, source_id, depth = row["url"], row["source_id"], row["depth"]
            owner = self._source_for_document_url(url, source_id)
            if (
                owner is None
                or owner.id != source_id
                or normalize_url(url) != url
                or not document_asset_url(url)
                or (self.options.max_depth and depth > self.options.max_depth)
                or is_obvious_low_value_url(url)[0]
                or (row["legacy_url"] and normalize_url(row["legacy_url"]) == url)
            ):
                continue
            kind = row["page_kind"]
            if (
                depth > 0
                and kind not in {None, "error"}
                and (
                    kind not in INCREMENTAL_PAGE_KINDS
                    or (
                        kind not in {"news_listing", "feed"}
                        and row["value_score"] < self.options.min_value_score
                    )
                )
            ):
                continue
            if (
                self.options.since
                and self._before_cutoff(
                    url,
                    source_id,
                    depth,
                    _date_from_url(url) or self.store.article_hint(url),
                    linked_document=True,
                )[0]
            ):
                continue
            queued.setdefault(source_id, []).append((row["queued_at"] or 0, url))
        if not queued:
            return None
        attempts = self.store.last_document_attempts(set(queued))
        # A source that just tried a document goes behind equally old work.
        waiting_since, source_id = min(
            (max(documents[0][0], attempts.get(source_id, 0)), source_id)
            for source_id, documents in queued.items()
        )
        limit = min(
            (
                limit
                for limit in (self.options.max_pages, self.options.max_pages_per_source)
                if limit
            ),
            default=0,
        )
        capacity = max(1, _attachment_slots(limit))
        return source_id, {url for _, url in queued[source_id][:capacity]}, waiting_since

    def _source_for_url(self, url: str) -> SourceConfig | None:
        """Return the configured source that owns a discovered URL."""

        candidates = {
            **self.configured_sources,
            **self.sources,
        }
        owner_id = source_id_for_url(
            url,
            {
                source_id: (source.allowed_hosts, source.blocked_hosts)
                for source_id, source in candidates.items()
            },
        )
        return candidates.get(owner_id)

    def _source_for_document_url(
        self, url: str, preferred_source_id: str, *, requested_url: str = ""
    ) -> SourceConfig | None:
        """Resolve a linked shared upload under the article's source only."""

        shared_request = is_shared_campus_upload_document(requested_url) or is_smile_word_form(
            requested_url
        )
        smile_form = is_smile_word_form(url)
        shared_target = smile_form or is_shared_campus_upload_document(url)
        if shared_request and (not shared_target or requested_url != url):
            return None
        if shared_target:
            if smile_form and preferred_source_id != SMILE_SOURCE_ID:
                return None
            linked_url = requested_url or url
            if linked_url != url or not self.store.linked_public_document(
                linked_url, preferred_source_id
            ):
                return None
            source = self.configured_sources.get(preferred_source_id) or self.sources.get(
                preferred_source_id
            )
            if (
                source is not None
                and not source.discovery_only
                and not host_matches(url, source.blocked_hosts)
            ):
                return source
            return None
        owner = self._source_for_url(url)
        return owner

    def _before_cutoff(
        self,
        url: str,
        source_id: str,
        depth: int,
        published_at: str,
        *,
        linked_document: bool,
        rolling_refresh: bool = False,
    ) -> tuple[bool, str]:
        """Decide whether a dated URL should be excluded from this run."""

        explicit_since = _parse_since(self.options.since)
        if explicit_since and not _is_after_since(published_at, explicit_since):
            return True, f"published {published_at} is before --since {self.options.since}"
        # A date beside a file can describe a regulation issued years before
        # the article that links it. The article already passed discovery.
        if linked_document or rolling_refresh:
            return False, ""
        incremental_since = self.source_since.get(source_id)
        if incremental_since and not _is_after_since(published_at, incremental_since):
            # A current shallow listing can expose a gap older than the newest
            # stored article. Fetch that unseen item, while still refusing to
            # replay known articles and deep historical archives.
            if depth > 4 or self.store.article_exists(url) or self.store.article_alias_exists(url):
                return True, f"published {published_at} is before incremental cutoff"
        return False, ""

    def _zhc_refresh_item(
        self, url: str, source: SourceConfig, depth: int, parent: str
    ) -> ZHCRollingListingItem | None:
        """Recheck the archived listing and article before refreshing a reused URL."""
        if (
            not self.options.incremental
            or source.id != ZHC_SOURCE_ID
            or source.discovery_only
            or not (parent and 0 < depth <= 4)
        ):
            return None
        listing = self.store.public_refresh_snapshot(parent, source.id)
        if (
            not listing
            or listing["page_kind"] != "news_listing"
            or listing["depth"] > 3
            or normalize_url(listing["final_url"]) != normalize_url(parent)
        ):
            return None
        captured = _published_datetime(listing["fetched_at"])
        if captured is None:
            return None
        today = datetime.now(SHANGHAI).date()
        captured_day = captured.astimezone(SHANGHAI).date()
        if not today - timedelta(days=30) <= captured_day <= today:
            return None
        cached = self._zhc_listing_items.get(parent)
        if cached is None or cached[0] != listing["sha256"]:
            raw = archive_file(self.store.data_dir, listing["raw_path"], "pages")
            try:
                body = raw.read_bytes() if raw else b""
            except OSError:
                return None
            if not body or hashlib.sha256(body).hexdigest() != listing["sha256"]:
                return None
            items = zhc_rolling_listing_items(
                _decode_zhc_rolling(body, {"content-type": listing["content_type"]}), parent
            )
            cached = (listing["sha256"], items)
            self._zhc_listing_items[parent] = cached
        item = cached[1].get(url)
        if item is None or item.day > captured_day:
            return None
        day = item.day
        saved = self.store.public_refresh_snapshot(url, source.id)
        if (
            not saved
            or saved["page_kind"] not in {"article", "news_article"}
            or not saved["published_at"]
            or normalize_url(saved["final_url"]) != url
        ):
            return None
        if (address := _published_datetime(_date_from_url(url))) and day <= address.date():
            return None
        published = _published_datetime(saved["published_at"])
        updated = _published_datetime(saved["updated_at"])
        if any(previous and day <= previous.date() for previous in (published, updated)):
            archived = _published_datetime(saved["page_published_at"])
            # Article and outbox may already be committed when the raw page save fails.
            if not (
                published
                and day == published.date()
                and archived
                and archived.date() < day
                and self.store.zhc_refresh_day(url) == day
            ):
                return None
        for timestamp in (saved["fetched_at"], saved["completed_at"]):
            if (previous := _published_datetime(timestamp)) and day <= previous.astimezone(
                SHANGHAI
            ).date():
                return None
        return item

    async def _enqueue(
        self,
        url: str,
        source: SourceConfig,
        depth: int,
        parent: str,
        published_at: str = "",
        *,
        fresh_attachment: bool = False,
        linked_article_document: bool = False,
    ) -> None:
        if source.id == self.recovery_source:
            return
        url = normalize_url(url)
        linked_source = source
        if url and linked_article_document:
            source = self._source_for_document_url(url, linked_source.id)
        else:
            source = self._source_for_url(url) if url else None
        if (
            source is None
            or source.id == self.recovery_source
            or (fresh_attachment and source.discovery_only)
        ):
            return
        is_sitemap = urlsplit(url).path.lower().endswith("sitemap.xml")
        is_document = document_asset_url(url)
        if is_document and archive_suffix(url) and not fresh_attachment:
            # A site listing or navigation link is not an article attachment.
            return
        low_value, _ = is_obvious_low_value_url(url)
        if not url or (looks_like_asset(url) and not is_sitemap and not is_document) or low_value:
            return
        if self.options.max_depth and depth > self.options.max_depth:
            return
        if url in self.enqueued:
            return
        # A date encoded in a USTC article URL is more reliable than a hint
        # parsed from surrounding listing text, which may belong to a nearby
        # link or banner.
        refresh = self._zhc_refresh_item(url, source, depth, parent) if not is_document else None
        refresh_day = refresh.day if refresh else None
        if source.id == ZHC_SOURCE_ID and (pinned_day := self.store.zhc_refresh_day(url)):
            if refresh_day is None or refresh_day < pinned_day:
                return
        published_at = (
            refresh_day.isoformat()
            if refresh_day
            else _date_from_url(url) or published_at or self.store.article_hint(url)
        )
        if self.options.incremental and not published_at and depth > 4 and not fresh_attachment:
            self.store.mark_filtered(url, "incremental skip: undated deep link")
            return
        linked_document = fresh_attachment and is_document
        before_cutoff, cutoff_reason = self._before_cutoff(
            url,
            source.id,
            depth,
            published_at,
            linked_document=linked_document,
            rolling_refresh=refresh_day is not None,
        )
        if before_cutoff:
            self.store.mark_filtered(url, cutoff_reason)
            return
        # In incremental mode, avoid re-crawling old document attachments that
        # were discovered from listing pages.  PDF/Word/etc. notices without a
        # date hint are assumed to be legacy attachments; new attachments are
        # still downloaded when linked from an accepted article.
        if self.options.incremental and is_document and not published_at and not fresh_attachment:
            self.store.mark_filtered(url, "incremental skip: document without date hint")
            return
        priority = (
            url_priority(url, source.id, parent, published_at) if self.options.news_first else 0
        )
        revive_current = refresh_day is not None or bool(
            self.source_since.get(source.id)
            and depth <= 4
            and self.store.needs_current_article_repair(url)
        )
        if self.store.enqueue(
            url,
            source.id,
            depth,
            parent,
            priority,
            revive_current=revive_current,
            zhc_refresh_day=refresh_day,
        ):
            self.enqueued.add(url)
            if source.id in self.sources:
                if refresh:
                    self._queued_zhc_refreshes[url] = refresh
                await self.queue.put(
                    self._queue_item(
                        url, source, depth, parent, priority, linked_document=linked_document
                    )
                )

    def _queue_item(
        self,
        url: str,
        source: SourceConfig,
        depth: int,
        parent: str,
        priority: int,
        *,
        linked_document: bool,
    ) -> CrawlQueueItem:
        # Both the starting queue and newly accepted articles draw from one
        # allowance. Keep this temporary boost out of the persisted frontier.
        total = self.options.max_pages
        per_source = self.options.max_pages_per_source
        if url in self.recovery_documents:
            priority = MAX_URL_PRIORITY + 1
            self._promoted_documents[source.id] += 1
        elif (
            linked_document
            and self.options.incremental
            and self.options.news_first
            and not source.discovery_only
            and (total or per_source)
            and (not total or self._promoted_documents.total() < _attachment_slots(total))
            and (
                not per_source
                or self._promoted_documents[source.id] < _attachment_slots(per_source)
            )
        ):
            priority = MAX_URL_PRIORITY + 1
            self._promoted_documents[source.id] += 1
        self._queue_sequence += 1
        return -priority, self._queue_sequence, url, source.id, depth, parent

    def _reserve_secondary_channels(self, items: list[CrawlQueueItem]) -> list[CrawlQueueItem]:
        if not self.options.incremental or not self.options.secondary_sources or not items:
            return items
        budget = self.options.max_pages_per_source or self.options.max_pages
        if self.options.max_pages:
            budget = min(budget, self.options.max_pages // len(self.sources))
        allowance = min(2, budget // 6)
        if not allowance:
            return items

        seeds = {
            source.id: {normalize_url(seed) for seed in source.seed_urls if seed}
            for source in self.sources.values()
            if not source.discovery_only and source.id != self.recovery_source
        }
        by_source: dict[str, list[CrawlQueueItem]] = {}
        for item in items:
            if item[3] in seeds:
                by_source.setdefault(item[3], []).append(item)
        sources_with_backlog = {
            source_id for source_id, queued in by_source.items() if len(queued) > budget
        }
        seed_urls = {url for source_id in sources_with_backlog for url in seeds[source_id]}
        recent = self.store.recent_publication_channels(seed_urls, datetime.now(SHANGHAI))
        if not recent:
            return items

        promoted: dict[str, int] = {}
        for source_id in sorted(sources_with_backlog):
            order = sorted(by_source[source_id])
            candidates = sorted(
                (recent[url], url)
                for _, _, url, _, _, _ in order[budget:]
                if url in recent and url not in seeds[source_id]
            )[:allowance]
            if not candidates:
                continue
            # Keep the first scheduled seed ahead of these channels. Reserved
            # documents still have a strictly higher priority.
            for priority, _, url, _, _, _ in order[:budget]:
                if url in seeds[source_id] and priority >= -MAX_URL_PRIORITY:
                    promoted[url] = len(promoted)
                    break
            for _, url in candidates:
                promoted[url] = len(promoted)
        return [
            (-MAX_URL_PRIORITY, promoted[item[2]] - len(promoted), *item[2:])
            if item[2] in promoted
            else item
            for item in items
        ]

    async def _seed_queue(self) -> None:
        rows = self.store.pending()
        if self.options.incremental:
            protocol_listing_twins = self.store.verified_http_listing_twins(
                row["url"] for row in rows if row["source_id"] in self.sources
            )
            rows_by_url = {row["url"]: row for row in rows}
            aliases = {
                url: "https:" + url[5:]
                for url in protocol_listing_twins
                if "https:" + url[5:] in rows_by_url
            }
            promoted_aliases = {
                url: canonical
                for url, canonical in aliases.items()
                if not protocol_listing_twins[url]
            }
            canonical_urls = set(promoted_aliases.values())
            for url, canonical in aliases.items():
                self.enqueued.add(url)
                self.store.defer_verified_http_listing_twin(url, canonical)
            if aliases:
                compacted = []
                placed: set[str] = set()
                for row in rows:
                    url = row["url"]
                    if url in promoted_aliases:
                        canonical = promoted_aliases[url]
                        if canonical not in placed:
                            compacted.append(rows_by_url[canonical])
                            placed.add(canonical)
                        continue
                    if url in aliases:
                        continue
                    if url in canonical_urls and url in placed:
                        continue
                    if url in canonical_urls:
                        placed.add(url)
                    compacted.append(row)
                rows = compacted
        if self.recovery_documents:
            # Give the selected documents first access to the existing shared allowance.
            rows.sort(key=lambda row: row["url"] not in self.recovery_documents)
        # Use the same ordered frontier for deduplication and queueing. Workers
        # start after this pass, so every pending URL is known before discovery.
        starting = []
        for row in rows:
            if row["source_id"] in self.sources:
                self.enqueued.add(row["url"])
            if (
                row["source_id"] not in self.configured_sources
                and row["source_id"] not in self.sources
            ):
                # Unit and supplemental catalogs are optional inputs. A run
                # that did not load one of those catalogs must not invalidate
                # its persisted handoffs.
                continue
            owner = self._source_for_document_url(row["url"], row["source_id"])
            if owner is None:
                self.store.mark_filtered(row["url"], "host has no configured source owner")
                continue
            source_id = owner.id
            if source_id != row["source_id"]:
                self.store.set_frontier_source(row["url"], source_id)
            if source_id not in self.sources:
                continue
            if source_id == self.recovery_source and row["url"] not in self.recovery_documents:
                continue
            if self.options.max_depth and int(row["depth"] or 0) > self.options.max_depth:
                self.store.mark_filtered(
                    row["url"],
                    f"depth {row['depth']} exceeds max depth {self.options.max_depth}",
                )
                continue
            if not normalize_url(row["url"]):
                self.store.mark_filtered(row["url"], "malformed URL placeholder")
                continue
            low_value, reason = is_obvious_low_value_url(row["url"])
            if low_value:
                self.store.mark_filtered(row["url"], reason)
                continue
            saved = self.store.page_snapshot(row["url"])
            # An error response says nothing about the value of the page.
            # Store.enqueue has already applied the retry policy.
            if saved and saved["page_kind"] == "error":
                saved = None
            if (
                self.options.incremental
                and int(row["depth"] or 0) > 0
                and saved
                and str(saved["page_kind"] or "unknown") not in INCREMENTAL_PAGE_KINDS
            ):
                self.store.mark_filtered(
                    row["url"],
                    f"incremental skip: existing {saved['page_kind']} page",
                )
                continue
            if (
                row["depth"] > 0
                and saved
                and saved["page_kind"] not in {"news_listing", "feed"}
                and int(saved["value_score"] or 0) < self.options.min_value_score
            ):
                self.store.mark_filtered(
                    row["url"],
                    f"previous score {saved['value_score']} below crawl threshold ({saved['page_kind']})",
                )
                continue
            linked_document = row["linked_document"] and document_asset_url(row["url"])
            refresh = self._zhc_refresh_item(
                row["url"], owner, row["depth"], row["discovered_from"]
            )
            refresh_day = refresh.day if refresh else None
            pinned_day = (
                zhc_frontier_refresh_day(row["last_error"]) if source_id == ZHC_SOURCE_ID else None
            )
            if pinned_day and (refresh_day is None or refresh_day < pinned_day):
                self.store.mark_filtered(
                    row["url"], "incremental cutoff: verified ZHC listing date changed"
                )
                self.enqueued.discard(row["url"])
                continue
            if refresh_day and refresh_day != pinned_day:
                self.store.pin_pending_zhc_refresh(row["url"], row["discovered_from"], refresh_day)
            published_at = (
                refresh_day.isoformat()
                if refresh_day
                else _date_from_url(row["url"]) or self.store.article_hint(row["url"])
            )
            if archive_suffix(row["url"]) and (not linked_document or owner.discovery_only):
                self.store.mark_filtered(row["url"], "archive without a public article owner")
                continue
            if (
                self.options.incremental
                and not published_at
                and int(row["depth"] or 0) > 4
                and not linked_document
            ):
                self.store.mark_filtered(row["url"], "incremental skip: undated deep link")
                continue
            before_cutoff, cutoff_reason = self._before_cutoff(
                row["url"],
                source_id,
                int(row["depth"] or 0),
                published_at,
                linked_document=linked_document and not owner.discovery_only,
                rolling_refresh=refresh_day is not None,
            )
            if before_cutoff:
                self.store.mark_filtered(row["url"], cutoff_reason)
                if source_id == ZHC_SOURCE_ID:
                    # A newer listing may still supply qualified evidence later this run.
                    self.enqueued.discard(row["url"])
                continue
            priority = int(row["priority"] or 0)
            if self.options.news_first:
                priority = url_priority(
                    row["url"],
                    source_id,
                    row["discovered_from"] or "",
                    published_at,
                    page_kind=saved["page_kind"] if saved else "",
                )
                # Seed URLs are given a fair turn before the legacy backlog.
                if row["depth"] == 0 and not row["discovered_from"]:
                    priority = max(500, priority)
                self.store.set_frontier_priority(row["url"], priority)
            if refresh:
                self._queued_zhc_refreshes[row["url"]] = refresh
            starting.append(
                self._queue_item(
                    row["url"],
                    owner,
                    row["depth"],
                    row["discovered_from"] or "",
                    priority,
                    linked_document=linked_document,
                )
            )
        for item in self._reserve_secondary_channels(starting):
            await self.queue.put(item)

    async def _process(self, url: str, source_id: str, depth: int, parent: str) -> None:
        source = self.sources[source_id]
        smile_form = is_smile_word_form(url)
        if smile_form and self._source_for_document_url(url, source_id) is None:
            self.store.mark_filtered(
                url, "Smile Word form is not linked from a public Smile article"
            )
            return
        refresh = self._zhc_refresh_item(url, source, depth, parent)
        refresh_day = refresh.day if refresh else None
        queued = self._queued_zhc_refreshes.pop(url, None)
        pinned_day = self.store.zhc_refresh_day(url) if source_id == ZHC_SOURCE_ID else None
        if (queued and refresh != queued) or (pinned_day and refresh_day != pinned_day):
            self.store.mark_filtered(url, "incremental cutoff: verified ZHC listing date changed")
            return
        if refresh_day and pinned_day is None:
            self.store.pin_pending_zhc_refresh(url, parent, refresh_day)
        async with self._counter_lock:
            if self.options.max_pages and self.processed >= self.options.max_pages:
                return
            if (
                self.options.max_pages_per_source
                and self.source_counts.get(source_id, 0) >= self.options.max_pages_per_source
            ):
                return
            self.processed += 1
            self.source_counts[source_id] = self.source_counts.get(source_id, 0) + 1
        self.store.mark_processing(url)
        max_bytes = MAX_OBJECT_SIZE if document_asset_url(url) else None
        if smile_form:
            response = await self.fetcher.fetch(url, max_bytes=max_bytes, anonymous_direct=True)
        else:
            response = await self.fetcher.fetch(url, max_bytes=max_bytes)
        try:
            if response.error == LARGE_VIDEO_SOURCE_ONLY:
                self.store.mark_filtered(url, LARGE_VIDEO_SOURCE_ONLY, processing=True)
                return
            body_sample = response.body
            if response.body_path:
                body_path = Path(response.body_path)
                with body_path.open("rb") as handle:
                    body_sample = handle.read(65_536)
                if (
                    not response.error
                    and response.status == 200
                    and body_path.stat().st_size > MAX_ARCHIVED_VIDEO_BYTES
                    and (
                        is_video_asset(url, response.content_type)
                        or is_video_asset(response.final_url, response.content_type)
                        or video_file(body_path, body_sample)
                    )
                ):
                    self.store.mark_filtered(url, LARGE_VIDEO_SOURCE_ONLY, processing=True)
                    return
            invalid_document = ""
            if (
                smile_form
                and 0 < response.status < 400
                and response.status != 200
                and not response.error
            ):
                response.error = "Smile Word form did not return a complete response"
            if (
                not response.error
                and response.status == 200
                and (document_asset_url(url) or document_asset_url(response.final_url))
            ):
                response_source = self._source_for_document_url(
                    response.final_url, source.id, requested_url=url
                )
                shared_upload = smile_form or is_shared_campus_upload_document(url)
                linked_document = (
                    self.store.linked_public_document(url, source.id)
                    if shared_upload
                    else self.store.linked_document(url)
                )
                requested_archive = archive_suffix(url)
                redirected_archive = archive_suffix(response.final_url)
                if (requested_archive or redirected_archive) and (
                    source.discovery_only or not linked_document or response_source != source
                ):
                    invalid_document = "archive download outside the article's configured source"
                elif shared_upload and (not linked_document or response_source != source):
                    invalid_document = "shared campus upload is not linked from this source article"
                elif requested_archive and redirected_archive not in ("", requested_archive):
                    invalid_document = "archive format changed on redirect"
                else:
                    target = response.final_url if redirected_archive else url
                    invalid_document = (
                        document_download_file_error(target, response.body_path, body_sample)
                        if response.body_path
                        else document_download_error(target, response.body)
                    )
                    if redirected_archive and not requested_archive and not invalid_document:
                        response.content_type = download_media_type(
                            target, response.content_type, body_sample
                        )
                if smile_form and not invalid_document:
                    # Inspect the package independently of the server's Content-Type.
                    probe_mime = "application/octet-stream"
                    mime = (
                        download_media_type_file(url, probe_mime, response.body_path, body_sample)
                        if response.body_path
                        else download_media_type(url, probe_mime, response.body)
                    )
                    if mime == probe_mime:
                        invalid_document = "Smile Word form did not return a DOCX package"
                    else:
                        response.content_type = mime
                if invalid_document:
                    response.error = invalid_document
            if response.error or response.status >= 400 or response.status == 0:
                page = PageDocument(
                    requested_url=url,
                    final_url=response.final_url,
                    status=response.status,
                    content_type=response.content_type,
                    fetched_at=datetime.now().astimezone().isoformat(timespec="seconds"),
                    title="",
                    canonical_url=url,
                    html="",
                    links=[],
                    images=[],
                    error=response.error or f"http {response.status}",
                    blocked_by_robots=response.blocked_by_robots,
                )
                result = score_page(
                    url=url,
                    final_url=response.final_url,
                    status=response.status,
                    content_type=response.content_type,
                    blocked_by_robots=response.blocked_by_robots,
                )
                page.page_kind = result.page_kind
                page.access_mode = result.access_mode
                page.value_score = result.value_score
                page.value_tier = result.value_tier
                page.score_reasons = result.score_reasons
                page.published_at = result.published_at
                if refresh_day is None:
                    self.store.save_page(page, source_id, depth, parent)
                self.store.mark_done(url, page.error)
                self.store.failure(url, source_id, page.error, response.status)
                self.errors += 1
                self.failure_diagnostics.record(
                    url,
                    source_id,
                    kind=(
                        "document_error_page"
                        if invalid_document
                        else "http_status"
                        if response.status >= 400
                        else "body_size_limit"
                        if response.error.startswith("body exceeds ")
                        else "transport_error"
                    ),
                    status=response.status,
                )
                return
            if refresh_day and (
                response.status != 200
                or response.blocked_by_robots
                or normalize_url(response.final_url) != url
                or not _is_html(response.content_type, response.final_url, response.body)
            ):
                self.store.mark_done(url)
                return
            if _is_xml(response.content_type, response.final_url) and not looks_like_binary(
                response.body
            ):
                xml_text = _decode(response.body, response.headers)
                page = PageDocument(
                    requested_url=url,
                    final_url=response.final_url,
                    status=response.status,
                    content_type=response.content_type,
                    fetched_at=datetime.now().astimezone().isoformat(timespec="seconds"),
                    title="sitemap/feed",
                    canonical_url=response.final_url,
                    html=xml_text,
                    links=_xml_links(response.body, response.headers, response.final_url),
                    images=[],
                    raw_body=response.body,
                )
                page.page_kind = "sitemap" if "sitemap" in url.lower() else "feed"
                page.access_mode = "public"
                page.value_score = 18
                page.value_tier = "audit_only"
                page.score_reasons = ["discovery feed; useful for URL coverage, not article index"]
                self.store.save_page(page, source_id, depth, parent)
                self.store.save_links(url, source_id, [(target, "page") for target in page.links])
                for target in page.links:
                    await self._enqueue(target, source, depth + 1, url)
                self.store.mark_done(url)
                return
            if not _is_html(response.content_type, response.final_url, response.body):
                # Some download handlers redirect to an opaque path. Keep the
                # requested URL as the key used by the article's document link.
                if response.status == 200 and (
                    document_asset_url(response.final_url or url)
                    or (
                        document_asset_url(url)
                        and looks_like_binary(body_sample)
                        and not response.content_type.startswith("image/")
                        and self._source_for_document_url(
                            response.final_url, source.id, requested_url=url
                        )
                        is not None
                    )
                ):
                    asset_result = score_page(
                        url=url,
                        final_url=response.final_url,
                        title=response.final_url.rsplit("/", 1)[-1],
                        body_text="",
                        status=response.status,
                        content_type=response.content_type,
                        document_link_count=1,
                    )
                    document_page = PageDocument(
                        requested_url=url,
                        final_url=response.final_url,
                        status=response.status,
                        content_type=response.content_type,
                        fetched_at=datetime.now().astimezone().isoformat(timespec="seconds"),
                        title=response.final_url.rsplit("/", 1)[-1],
                        canonical_url=response.final_url,
                        html="",
                        links=[],
                        images=[],
                        page_kind=asset_result.page_kind,
                        access_mode=asset_result.access_mode,
                        value_score=asset_result.value_score,
                        value_tier=asset_result.value_tier,
                        score_reasons=asset_result.score_reasons,
                        published_at=asset_result.published_at,
                    )
                    self.store.save_page(document_page, source_id, depth, parent)
                    if response.body_path:
                        await self.store.save_asset_file_async(
                            url=url,
                            source_url=parent,
                            body_path=response.body_path,
                            mime_type=response.content_type,
                            access_mode=asset_result.access_mode,
                            value_score=asset_result.value_score,
                            score_reasons=asset_result.score_reasons,
                            refresh_publications=True,
                        )
                    else:
                        self.store.save_asset(
                            url=url,
                            source_url=parent,
                            body=response.body,
                            mime_type=response.content_type,
                            access_mode=asset_result.access_mode,
                            value_score=asset_result.value_score,
                            score_reasons=asset_result.score_reasons,
                            refresh_publications=True,
                        )
                    self.store.mark_done(url)
                    return
                self.store.mark_done(url)
                return
            html = (
                _decode_zhc_rolling(response.body, response.headers)
                if refresh
                else _decode(response.body, response.headers)
            )
            page = extract_page(response.final_url, html, response.content_type, source_id)
            page.requested_url = url
            page.final_url = response.final_url
            page.status = response.status
            page.fetched_at = datetime.now().astimezone().isoformat(timespec="seconds")
            page.raw_body = response.body
            owner = None
            if page.article:
                # The page source records where the response was fetched, while
                # the article belongs to the configured source that owns its
                # canonical URL.  A discovery page can therefore publish an
                # article whose canonical URL is hosted by another USTC source;
                # preserve the fetched page's source_id and route the article,
                # media, and sync event through the canonical owner.
                owner = self._source_for_url(page.article.url)
                if owner is None:
                    # An external canonical URL is not a publication owned by
                    # this crawler.  Keep the raw fetched page for audit, but do
                    # not turn an escaped canonical page into a searchable or
                    # publishable article.
                    page.article = None
                else:
                    page.article.source_id = owner.id
            requested_published_at = _date_from_url(url)
            if page.article and requested_published_at and refresh_day is None:
                page.article.published_at = page.explicit_published_at or requested_published_at
            documents = {target for target in page.links if document_asset_url(target)}
            body_digest = hashlib.sha256(response.body).hexdigest()
            duplicate_of = (
                self.store.duplicate_page_url(
                    body_digest,
                    url,
                    prefer_article=page.article is not None,
                )
                if len(response.body) >= MIN_DUPLICATE_BODY_BYTES
                else ""
            )
            if (
                not duplicate_of
                and page.article is not None
                and len(page.article.body_text.strip()) >= MIN_DEDUP_BODY_TEXT_CHARS
            ):
                content_hash = hashlib.sha256(
                    page.article.body_text.encode("utf-8", errors="replace")
                ).hexdigest()
                duplicate_of = self.store.article_content_duplicate(
                    page.article.source_id,
                    content_hash,
                    page.article.url,
                )
            result = score_page(
                url=url,
                final_url=response.final_url,
                title=page.title,
                body_text=page.article.body_text if page.article else "",
                html=html,
                status=response.status,
                content_type=response.content_type,
                has_article=page.article is not None,
                published_at=page.article.published_at if page.article else "",
                link_count=len(page.links),
                article_links=page.links,
                document_link_count=len(documents),
                duplicate=bool(duplicate_of),
            )
            page.page_kind = result.page_kind
            page.access_mode = result.access_mode
            page.value_score = result.value_score
            page.value_tier = result.value_tier
            page.score_reasons = result.score_reasons
            page.published_at = result.published_at
            page.duplicate_of = duplicate_of
            article = page.article
            if refresh:
                actual_date = _published_datetime(article.published_at) if article else None
                if (
                    not article
                    or article.url != url
                    or " ".join(article.title.split()) != refresh.title
                    or actual_date is None
                    or actual_date.date() != refresh.day
                    or result.access_mode != "public"
                    or result.value_score < self.options.min_value_score
                    or duplicate_of
                    or not zhc_rolling_detail_matches(html, article, refresh)
                ):
                    # The listing permits one check. Only a corroborating detail page can replace the article.
                    self.store.mark_done(url)
                    return
            if article and (result.value_score < self.options.min_value_score or duplicate_of):
                # Keep the raw HTML and score, but do not leave a low-value or
                # duplicate article in the searchable article table.
                page.article = None
            suppressed_by_cutoff = False
            refresh_existing_before_cutoff = refresh_day is not None
            explicit_since = _parse_since(self.options.since)
            if (
                article
                and explicit_since
                and not _is_after_since(article.published_at, explicit_since)
            ):
                # Keep page.article attached so save_page does not interpret a
                # caller-selected cutoff as the article disappearing from the site.
                article = None
                suppressed_by_cutoff = True
            incremental_since = self.source_since.get(source_id)
            if (
                article
                and incremental_since
                and not _is_after_since(article.published_at, incremental_since)
                and (self.store.article_exists(article.url) or self.store.article_exists(url))
            ):
                # The network page was fetched and parsed already. Refresh the
                # existing record so its fields and bundle remain an exact view of
                # the archived raw HTML, but do not redownload historical media.
                refresh_existing_before_cutoff = True
            if refresh_day is None:
                self.store.save_page(
                    page, source_id, depth, parent, digest=body_digest, duplicate_resolved=True
                )
            links = [
                (target, "asset" if looks_like_asset(target) else "page") for target in page.links
            ]
            self.store.save_links(url, source_id, links)
            if refresh_day:
                # An old record inside a rolling notice can link back to the notice
                # itself. Its date must not replace the corroborated publication date.
                page.link_dates[url] = refresh_day.isoformat()
            for target, published_at in page.link_dates.items():
                self.store.save_article_hint(target, published_at, url)
            fresh_attachment_links: set[str] = set()
            linked_article_documents: set[str] = set()
            if article and result.value_score >= self.options.min_value_score and not duplicate_of:
                hint = self.store.article_hint(article.url) or self.store.article_hint(url)
                if hint and not article.published_at:
                    article.published_at = hint
                # Persist the source HTML/Markdown snapshot and enqueue it. Image
                # bytes are fetched lazily by the publication server or by the
                # explicit archival ``download-images`` command.
                documents = article_document_urls(
                    article,
                    documents,
                    page_html=html,
                    allow_smile_word_forms=(
                        response.status == 200
                        and result.access_mode == "public"
                        and not response.blocked_by_robots
                    ),
                )
                documents = _strict_shared_upload_candidates(article.body_html, documents)
                self.store.save_article_and_enqueue_for_sync(
                    article,
                    run_id=self.sync_run_id if self.sync_run_started else None,
                    document_urls=documents,
                    outbox=self.outbox,
                )
                if refresh_day:
                    # A failed article/outbox transaction must leave the previous capture eligible for retry.
                    self.store.save_page(
                        page, source_id, depth, parent, digest=body_digest, duplicate_resolved=True
                    )
                self.articles += 1
                if (
                    documents
                    and owner is not None
                    and not owner.discovery_only
                    and result.access_mode == "public"
                ):
                    linked_article_documents = documents
                    # An old article can gain its first documents on a real refetch.
                    # Keep previous downloads and retry decisions intact.
                    if self.options.incremental:
                        fresh_attachment_links = (
                            self.store.unseen_document_urls(documents)
                            if refresh_existing_before_cutoff
                            else documents
                        )
                    else:
                        fresh_attachment_links = {
                            u for u in documents if archive_suffix(u) or is_smile_word_form(u)
                        }
            should_follow = (
                depth == 0
                or result.value_score >= self.options.min_value_score
                or result.page_kind in {"news_listing", "course_resource"}
                or url_priority(url, source_id, parent) >= 400
                or article_link_count(response.final_url or url, page.links)
                >= MIN_ARTICLE_LINK_SIGNAL
            )
            if (self.options.incremental and page.article is not None) or suppressed_by_cutoff:
                # Incremental discovery starts from refreshed listings. Article
                # pages contain archive navigation and related-content links that
                # otherwise expand back through the full historical site.
                should_follow = False
            if should_follow:
                # A duplicate page is kept out of the article index, but its
                # outlinks are still discovery evidence (e.g. a mirrored listing
                # whose copy is the only copy ever fetched).
                # A date hint must not turn a rejected article into a document source.
                if self.options.incremental and article:
                    follow_targets = [target for target in page.links if target not in documents]
                else:
                    follow_targets = list(page.links)
            elif fresh_attachment_links:
                follow_targets = [
                    target for target in page.links if target in fresh_attachment_links
                ]
            else:
                follow_targets = []
            for target in follow_targets:
                target_source = (
                    owner if target in linked_article_documents and owner is not None else source
                )
                await self._enqueue(
                    target,
                    target_source,
                    depth + 1,
                    url,
                    page.link_dates.get(target, ""),
                    fresh_attachment=target in fresh_attachment_links,
                    linked_article_document=target in linked_article_documents,
                )
            self.store.mark_done(url)

        finally:
            if response.body_path:
                await _remove_download(Path(response.body_path))

    def _refresh_attachments(self) -> int:
        """Drain each changed owner once, including work left by an interrupted crawl."""
        created = 0
        cursor = ""
        while pending := self.store.pending_article_assets(cursor):
            cursor = max(pending)
            for snapshot in self.store.sync_article_snapshot_page(article_urls=set(pending)):
                article = snapshot.article
                if article.source_id not in self.configured_sources:
                    continue
                try:
                    source = self.store.source_descriptor(article.source_id)
                    if not source.discovery_only:
                        assets = snapshot.assets_for_sync()
                        if not pending[article.url].issubset(assets):
                            raise FileNotFoundError("downloaded attachment missing from archive")
                        _, inserted = self.outbox.enqueue_article_with_status(
                            article,
                            self.store.data_dir,
                            source=source,
                            run_id=self.sync_run_id,
                            asset_paths=assets,
                        )
                        created += int(inserted)
                    # Clearing after the immutable insert is safe across crashes.
                    # Repeating the same snapshot reuses the existing event.
                    self.store.finish_article_assets(article.url)
                except (KeyError, OSError, ValueError) as exc:
                    self.errors += 1
                    self.failure_diagnostics.record(
                        article.url, article.source_id, kind="attachment_refresh", exception=exc
                    )
        return created

    async def _worker(self) -> None:
        while True:
            item = await self.queue.get()
            try:
                if item is self._stop_item:
                    return
                try:
                    await self._process(item[2], item[3], item[4], item[5])
                except Exception as exc:  # keep one malformed page from stopping a whole host
                    self.errors += 1
                    self.store.mark_done(item[2], f"{type(exc).__name__}: {exc}")
                    self.store.failure(item[2], item[3], f"{type(exc).__name__}: {exc}")
                    self.failure_diagnostics.record(
                        item[2], item[3], kind="processing_exception", exception=exc
                    )
            finally:
                self.queue.task_done()

    async def run(self) -> dict[str, int | list[str]]:
        workers: list[asyncio.Task[None]] = []
        completed = False
        try:
            self.prepare()
            if not self.sync_run_started:
                completed = True
                return {
                    "processed": 0,
                    "articles": 0,
                    "media": 0,
                    "errors": 0,
                    "secondary_sources": [],
                }
            await self._seed_queue()
            workers = [
                asyncio.create_task(self._worker()) for _ in range(max(1, self.options.concurrency))
            ]
            await self.queue.join()
            for _ in workers:
                await self.queue.put(self._stop_item)
            await asyncio.gather(*workers)
            attachment_updates = self._refresh_attachments()
            result: dict[str, int | list[str]] = {
                "processed": self.processed,
                "articles": self.articles,
                "media": self.media,
                "errors": self.errors,
                "attachment_updates": attachment_updates,
                **self.store.stats(),
            }
            if self.options.secondary_sources:
                result["secondary_sources"] = list(self.sources)
            if self.options.defer_new_large_attachments:
                result["deferred_large_attachments"] = len(self.outbox.deferred_large_attachments)
            self.store.finish_sync_run(
                self.sync_run_id,
                status="completed",
                pages=self.processed,
                articles=self.articles,
                media=self.media,
                errors=self.errors,
            )
            completed = True
            return result
        except BaseException as exc:
            for worker in workers:
                worker.cancel()
            if workers:
                await asyncio.gather(*workers, return_exceptions=True)
            if self.sync_run_started:
                interrupted = isinstance(exc, asyncio.CancelledError)
                self.store.finish_sync_run(
                    self.sync_run_id,
                    status="interrupted" if interrupted else "failed",
                    pages=self.processed,
                    articles=self.articles,
                    media=self.media,
                    errors=self.errors if interrupted else self.errors + 1,
                    last_error=f"{type(exc).__name__}: {exc}",
                )
            raise
        finally:
            self.failure_diagnostics.summary(completed=completed)


def run_crawl(options: CrawlOptions) -> dict[str, int | list[str]]:
    crawler = AsyncCrawler(options)

    async def runner() -> dict[str, int | list[str]]:
        try:
            return await crawler.run()
        finally:
            await crawler.close()

    return asyncio.run(runner())
