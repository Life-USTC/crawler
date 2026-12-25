"""Populate the server's URL-addressed R2 archive outside the article write path."""

from __future__ import annotations

import hashlib
import json
import math
import mmap
import re
import sqlite3
import time
from collections import Counter
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextlib import ExitStack, closing, contextmanager, nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path
from threading import Lock
from typing import Any
from urllib.parse import urlsplit

import httpx

from ..archive_paths import archive_path
from ..models import sanitize_text
from ..raster import detect_raster_type
from .client import _server_base

ARCHIVE_PATH = "/api/ingestion/publications/images"
MAX_INVENTORY_PAGE_SIZE = 60
MAX_BYTES = 64 * 1024**2
RASTER_TYPES = frozenset(
    {"image/avif", "image/bmp", "image/gif", "image/jpeg", "image/png", "image/tiff", "image/webp"}
)
HASH = re.compile(r"[a-f0-9]{64}")
RETRY_SECONDS = 24 * 60 * 60
ORIGIN_COOLDOWN_SECONDS = 60


@dataclass(frozen=True)
class LocalImage:
    path: Path
    size: int
    sha256: str
    content_type: str
    root: Path

    @contextmanager
    def open_verified(self, *, max_bytes: int = MAX_BYTES):
        """Keep the verified file open for the upload, including for large local images."""
        with ExitStack() as handles:
            stream = None
            try:
                resolved = self.path.resolve()
                if (
                    0 < self.size <= max_bytes
                    and resolved.is_relative_to(self.root)
                    and resolved.is_file()
                    and resolved.stat().st_size == self.size
                ):
                    image = handles.enter_context(resolved.open("rb"))
                    if hashlib.file_digest(image, "sha256").hexdigest() == self.sha256:
                        image.seek(0)
                        stream = image
            except OSError:
                pass
            yield stream


def local_images(
    db: Path,
    data_dir: Path,
    source: str | None,
    previous: dict[str, tuple[str, float]] | None = None,
) -> dict[str, LocalImage]:
    """Load local images in recency order, or for a server-ordered inventory scan."""
    data_dir = data_dir.resolve()
    sql = """
        SELECT m.url, m.local_path, m.size, m.sha256, lower(trim(m.mime_type))
        FROM media m
    """
    media_filter = """
        m.status = 'ok' AND m.size BETWEEN 1 AND ? AND m.local_path IS NOT NULL
          AND m.sha256 IS NOT NULL
    """
    article_filter = "a.publication_type IN ('news','notice')"
    if previous is None:
        sql += f"""
            JOIN article_media am ON am.image_url = m.url
            JOIN articles a ON a.url = am.article_url
            WHERE {media_filter} AND {article_filter}
        """
    else:
        sql += f"""
            WHERE {media_filter}
              AND m.url IN (
                SELECT am.image_url
                FROM article_media am
                JOIN articles a ON a.url = am.article_url
                WHERE {article_filter}
        """
    args: tuple[int | str, ...] = (MAX_BYTES,)
    if source is not None:
        sql += " AND a.source_id = ?"
        args += (source,)
    sql += " GROUP BY m.url ORDER BY MAX(am.created_at) DESC, m.url" if previous is None else ")"
    completed = {"archived", "already_archived"}
    images = {}
    with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
        for url, raw_path, size, sha256, content_type in connection.execute(sql, args):
            if content_type not in RASTER_TYPES or not HASH.fullmatch(sha256):
                continue
            digest = hashlib.sha256(sanitize_text(url).strip().encode()).hexdigest()
            if previous is not None:
                if previous.get(digest, ("", 0))[0] in completed:
                    continue
                if digest in images:
                    # Legacy URL variants can normalize to the same archive key.
                    # Use the original ordering to select the same file in that case.
                    images.clear()
                    return {
                        key: image
                        for key, image in local_images(db, data_dir, source).items()
                        if previous.get(key, ("", 0))[0] not in completed
                    }
            path = archive_path(data_dir, raw_path)
            images[digest] = LocalImage(path, size, sha256, content_type, data_dir)
    return images


def recent_registered_images(db: Path) -> dict[str, str]:
    """Read recent accepted URL registrations even when the crawler has no image file."""
    cutoff = (datetime.now(UTC) - timedelta(days=7)).date().isoformat()
    images: dict[str, str] = {}
    with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
        rows = connection.execute(
            "SELECT json_extract(payload_json, '$.imageSources') FROM sync_outbox "
            "WHERE status='acked' AND created_at>=? ORDER BY created_at DESC LIMIT 1000",
            (cutoff,),
        )
        for (value,) in rows:
            entries = json.loads(value) if value else None
            if not isinstance(entries, dict):
                continue
            for digest, url in entries.items():
                if not HASH.fullmatch(digest) or not isinstance(url, str):
                    continue
                try:
                    host = urlsplit(url).hostname
                except ValueError:
                    continue
                if host:
                    images.setdefault(digest, host)
    return images


def _validate_inventory(
    payload: Any, *, after: str | None, limit: int
) -> tuple[list[dict[str, Any]], str | None]:
    if not isinstance(payload, dict) or not isinstance(payload.get("images"), list):
        raise ValueError("invalid_image_inventory")
    next_after = payload.get("nextAfter")
    if next_after is not None and (
        not isinstance(next_after, str) or not HASH.fullmatch(next_after)
    ):
        raise ValueError("invalid_image_inventory_cursor")
    rows = payload["images"]
    if len(rows) > limit:
        raise ValueError("image_archive_invalid_inventory_page_length")
    previous = after
    for row in rows:
        if (
            not isinstance(row, dict)
            or not isinstance(row.get("hash"), str)
            or not HASH.fullmatch(row["hash"])
            or not isinstance(row.get("host"), str)
            or not isinstance(row.get("archived"), bool)
        ):
            raise ValueError("invalid_image_inventory_item")
        if previous is not None and row["hash"] <= previous:
            raise ValueError("image_archive_cursor_did_not_advance")
        previous = row["hash"]
    if next_after is not None and (
        (after is not None and next_after <= after)
        or (previous is not None and next_after < previous)
    ):
        raise ValueError("image_archive_cursor_did_not_advance")
    return rows, next_after


def _origin_retry_at(value: str | None, now: float) -> float:
    if value:
        value = value.strip()
        try:
            if value.isascii() and value.isdecimal():
                seconds = float(value)
                if math.isfinite(seconds) and seconds > 0:
                    return now + seconds
            else:
                deadline = parsedate_to_datetime(value)
                if deadline.tzinfo is not None and deadline.timestamp() > now:
                    return deadline.timestamp()
        except (TypeError, ValueError, OverflowError):
            pass
    return now + ORIGIN_COOLDOWN_SECONDS


class _OriginRequestPacer:
    def __init__(self, interval: float, global_interval: float | None):
        self._interval = interval
        self._global_interval = interval if global_interval is None else global_interval
        self._separate_hosts = self._global_interval < interval
        self._lock = Lock()
        self._last_started = -math.inf
        self._last_finished = -math.inf
        self._last_unrestricted_finish = -math.inf
        self._last_host_start: dict[str, float] = {}

    def start(self, host: str) -> None:
        with self._lock:
            ready_at = self._last_started + self._global_interval
            if self._separate_hosts:
                if host:
                    ready_at = max(
                        ready_at,
                        self._last_host_start.get(host, -math.inf) + self._interval,
                        self._last_unrestricted_finish + self._interval,
                    )
                else:
                    # An unrestricted redirect can contact any of the preceding hosts.
                    ready_at = max(ready_at, self._last_finished + self._interval)
            time.sleep(max(0, ready_at - time.monotonic()))
            self._last_started = time.monotonic()
            if self._separate_hosts and host:
                self._last_host_start[host] = self._last_started

    def finish(self, host: str) -> None:
        if self._separate_hosts:
            finished_at = time.monotonic()
            with self._lock:
                self._last_finished = max(self._last_finished, finished_at)
                if not host:
                    self._last_unrestricted_finish = finished_at


def archive_images(
    *,
    db: str,
    data_dir: str,
    server: str,
    secret: str,
    limit: int,
    source: str | None = None,
    inventory: bool = False,
    inventory_page_size: int | None = None,
    inventory_through: str | None = None,
    recent: bool = False,
    retry_only: bool = False,
    fetch_missing: bool = False,
    dry_run: bool = False,
    restart: bool = False,
    origin_interval: float = 1,
    overlap_origins: bool = False,
    origin_global_interval: float | None = None,
    origin_concurrency: int | None = None,
) -> dict[str, int | str | None]:
    """One bounded run. Persist the cursor after each processed inventory batch."""
    if limit < 1 or not math.isfinite(origin_interval) or origin_interval < 1:
        raise ValueError("image archive limit and origin interval must be positive")
    if retry_only and (inventory or recent or source is not None or restart):
        raise ValueError("invalid_image_retry_selection")
    fetch_missing = fetch_missing or retry_only
    if fetch_missing and not (inventory or recent or retry_only):
        raise ValueError("origin backfill requires the production inventory")
    if overlap_origins and not (inventory and fetch_missing):
        raise ValueError("invalid_image_origin_overlap_requires_fetching_inventory")
    if origin_concurrency is not None and (not overlap_origins or origin_concurrency not in (2, 3)):
        raise ValueError("invalid_image_origin_concurrency")
    if origin_global_interval is not None and (
        not overlap_origins
        or not math.isfinite(origin_global_interval)
        or origin_global_interval < 0.85
        or (origin_global_interval < 1 and origin_interval < 2)
    ):
        raise ValueError("invalid_image_origin_global_interval")
    if inventory_page_size is not None and (
        not inventory or not 1 <= inventory_page_size <= MAX_INVENTORY_PAGE_SIZE
    ):
        raise ValueError("invalid_image_inventory_page_size")
    if inventory_through is not None and (not inventory or not HASH.fullmatch(inventory_through)):
        raise ValueError("invalid_image_inventory_bound")
    origin = _server_base(server)
    origin_workers = origin_concurrency if origin_concurrency is not None else 2
    checkpoint_key = (
        f"{origin}#inventory-through={inventory_through}" if inventory_through else origin
    )
    directory = Path(data_dir)
    images: dict[str, LocalImage] = {}
    if not (inventory or retry_only):
        images = local_images(Path(db), directory, source)
    counts: Counter[str] = Counter()
    state_path = directory / "image-archive.sqlite"
    state_target = (
        state_path.resolve().as_uri() + "?mode=ro"
        if dry_run and state_path.is_file()
        else ":memory:"
        if dry_run
        else str(state_path)
    )
    with (
        closing(sqlite3.connect(state_target, uri=state_target.startswith("file:"))) as db_state,
        httpx.Client(
            base_url=origin,
            headers={"X-Publication-Ingestion-Secret": secret},
            follow_redirects=False,
            timeout=20,
        ) as http,
    ):
        if state_target == ":memory:" or not dry_run:
            db_state.executescript("""
                CREATE TABLE IF NOT EXISTS result (
                    server TEXT NOT NULL, hash TEXT NOT NULL, status TEXT NOT NULL,
                    retry_at REAL NOT NULL, host TEXT NOT NULL,
                    PRIMARY KEY(server,hash)
                );
                CREATE TABLE IF NOT EXISTS checkpoint (
                    server TEXT PRIMARY KEY, cursor TEXT
                );
                CREATE TABLE IF NOT EXISTS origin_cooldown (
                    server TEXT NOT NULL, host TEXT NOT NULL, retry_at REAL NOT NULL,
                    PRIMARY KEY(server,host)
                );
                CREATE INDEX IF NOT EXISTS result_retry_due ON result(server,retry_at,hash)
                WHERE status='retry' AND host<>'';
            """)
        previous = {}
        if not retry_only:
            previous = {
                row[0]: (row[1], row[2])
                for row in db_state.execute(
                    "SELECT hash,status,retry_at FROM result WHERE server=?", (origin,)
                )
            }
        if inventory:
            images = local_images(Path(db), directory, source, previous)
        checkpoint = None
        if not retry_only:
            checkpoint = db_state.execute(
                "SELECT cursor FROM checkpoint WHERE server=?", (checkpoint_key,)
            ).fetchone()
        cursor = None if restart or checkpoint is None else checkpoint[0]
        stats = {"status": "dry_run" if dry_run else "complete", "next_after": cursor}
        overlap_counts: Counter[str] = Counter()
        if restart and not dry_run:
            db_state.execute("DELETE FROM checkpoint WHERE server=?", (checkpoint_key,))
            db_state.commit()

        def pending(digest: str) -> bool:
            status, next_retry = previous.get(digest, ("", 0))
            return status not in {"archived", "already_archived"} and next_retry <= time.time()

        def remember(digest: str, result: str, host: str, retry_at: float | None = None) -> None:
            if retry_at is None:
                retry_at = (
                    time.time() + RETRY_SECONDS
                    if result not in {"archived", "already_archived"}
                    else 0
                )
            db_state.execute(
                "INSERT OR REPLACE INTO result VALUES (?,?,?,?,?)",
                (origin, digest, result, retry_at, host),
            )
            db_state.commit()
            previous[digest] = (result, retry_at)

        origin_pacer = _OriginRequestPacer(origin_interval, origin_global_interval)
        cooldowns = (
            {}
            if dry_run
            else dict(
                db_state.execute(
                    "SELECT host,retry_at FROM origin_cooldown WHERE server=? AND retry_at>?",
                    (origin, time.time()),
                )
            )
        )

        def origin_post(digest: str, same_host: str = "") -> httpx.Response:
            path = f"{ARCHIVE_PATH}/{digest}"
            origin_pacer.start(same_host)
            try:
                if same_host:
                    return http.post(
                        f"{path}/same-host",
                        headers={"X-Publication-Archive-Origin-Host": same_host},
                    )
                return http.post(path)
            finally:
                origin_pacer.finish(same_host)

        def in_cooldown(digest: str, host: str) -> bool:
            cooldown = cooldowns.get(host.lower().rstrip("."), 0)
            if cooldown > time.time():
                remember(digest, "retry", host, retry_at=cooldown)
                counts["retry"] += 1
                return True
            return False

        def pause_origin(host: str, retry_at: float) -> None:
            host_key = host.lower().rstrip(".")
            cooldowns[host_key] = retry_at
            db_state.execute(
                "INSERT OR REPLACE INTO origin_cooldown VALUES (?,?,?)",
                (origin, host_key, retry_at),
            )

        def record_response(
            digest: str, host: str, response: httpx.Response, *, local_upload: bool = False
        ) -> None:
            if (
                response.status_code in {401, 403}
                or 300 <= response.status_code < 400
                or (response.status_code == 429 and local_upload)
            ):
                raise ValueError(f"image_archive_http_{response.status_code}")
            if response.status_code == 429:
                retry_at = _origin_retry_at(response.headers.get("Retry-After"), time.time())
                pause_origin(host, retry_at)
            if response.status_code == 404:
                result = "not_published"
            elif response.status_code in {400, 422}:
                try:
                    details = response.json()
                except ValueError:
                    details = None
                code = details.get("code") if isinstance(details, dict) else None
                upstream = details.get("upstreamStatus") if isinstance(details, dict) else None
                if code == "response_too_large":
                    result = "too_large"
                elif code == "redirect_disallowed":
                    result = "origin_redirect_disallowed"
                elif (
                    code == "upstream_status"
                    and isinstance(upstream, int)
                    and upstream in (403, 404, 410)
                ):
                    result = f"origin_http_{upstream}"
                elif code == "content_type" or response.status_code == 400:
                    result = "invalid_image"
                else:
                    result = "origin_unavailable"
            elif response.is_success:
                value = response.json()
                result = value.get("status") if isinstance(value, dict) else None
                if result not in {"archived", "already_archived"}:
                    raise ValueError("invalid_image_archive_response")
            else:
                result = "retry"
            remember(digest, result, host)
            counts[result] += 1

        def upload(digest: str, host: str = "") -> None:
            local = images.get(digest)
            if dry_run:
                counts["local" if local else "needs_origin"] += 1
                return
            with local.open_verified() if local else nullcontext() as body:
                if body is None:
                    if not (fetch_missing and host):
                        if not inventory:
                            remember(digest, "retry", host)
                        counts["needs_origin"] += 1
                        return
                    if in_cooldown(digest, host):
                        return
                try:
                    if body is not None and local is not None:
                        with mmap.mmap(body.fileno(), 0, access=mmap.ACCESS_READ) as image:
                            detected = detect_raster_type(image)
                        if detected is None:
                            remember(digest, "invalid_image", host)
                            counts["invalid_image"] += 1
                            return
                        response = http.put(
                            f"{ARCHIVE_PATH}/{digest}",
                            content=body,
                            headers={
                                "Content-Type": detected,
                                "Content-Length": str(local.size),
                                "X-Content-SHA256": local.sha256,
                            },
                        )
                    else:
                        response = origin_post(digest)
                except httpx.TransportError:
                    remember(digest, "retry", host)
                    counts["retry"] += 1
                    return
                record_response(digest, host, response, local_upload=body is not None)

        def upload_inventory_jobs(jobs: list[tuple[str, str]]) -> None:
            if not overlap_origins or dry_run or len(jobs) < 2:
                for digest, host in jobs:
                    upload(digest, host)
                return

            in_flight: dict[Future[httpx.Response], tuple[str, str]] = {}
            origin_jobs: list[tuple[str, str]] = []
            serial_jobs: list[tuple[str, str]] = []
            for digest, host in jobs:
                host = host.lower().rstrip(".")
                if digest in images or not host:
                    serial_jobs.append((digest, host))
                else:
                    origin_jobs.append((digest, host))

            def drain() -> None:
                done, _ = wait(in_flight, return_when=FIRST_COMPLETED)
                for future in done:
                    digest, host = in_flight.pop(future)
                    try:
                        response = future.result()
                    except httpx.TransportError:
                        # The Worker may still be fetching after a connection failure.
                        pause_origin(host, time.time() + ORIGIN_COOLDOWN_SECONDS)
                        remember(digest, "retry", host)
                        counts["retry"] += 1
                        continue
                    if response.status_code in {404, 405, 409}:
                        # Older deployments can lack the same-host route.
                        serial_jobs.append((digest, host))
                        overlap_counts["serial_origin_fallbacks"] += 1
                    else:
                        record_response(digest, host, response)

            with ThreadPoolExecutor(max_workers=origin_workers) as executor:
                while origin_jobs:
                    if len(in_flight) == origin_workers:
                        drain()
                        continue
                    active_hosts = {host for _, host in in_flight.values()}
                    # Keep each host's queue ordered while filling slots from other hosts.
                    ready = next(
                        (
                            index
                            for index, (_, host) in enumerate(origin_jobs)
                            if host not in active_hosts
                        ),
                        None,
                    )
                    if ready is None:
                        drain()
                        continue
                    digest, host = origin_jobs.pop(ready)
                    if not in_cooldown(digest, host):
                        in_flight[executor.submit(origin_post, digest, host)] = (digest, host)
                        overlap_counts["same_host_requests"] += 1
                while in_flight:
                    drain()

            # A local miss or an allowed cross-host redirect can use any registered origin.
            for digest, host in serial_jobs:
                upload(digest, host)

        if retry_only:
            now = time.time()
            retry_rows = db_state.execute(
                """
                SELECT r.hash, r.host FROM result r
                WHERE r.server=? AND r.status='retry' AND r.host<>'' AND r.retry_at<=?
                  AND NOT EXISTS (
                      SELECT 1 FROM origin_cooldown c
                      WHERE c.server=r.server AND c.host=r.host AND c.retry_at>?
                  )
                ORDER BY r.retry_at,r.hash LIMIT ?
                """,
                (origin, now, now, limit),
            ).fetchall()
            for digest, host in retry_rows:
                upload(digest, host)
        elif not inventory:
            candidates = recent_registered_images(Path(db)) if recent else dict.fromkeys(images, "")
            for digest, host in candidates.items():
                if counts.total() >= limit:
                    break
                if pending(digest):
                    upload(digest, host)
        else:
            if overlap_origins and not dry_run:
                overlap_counts.update(same_host_requests=0, serial_origin_fallbacks=0)
            if fetch_missing:
                # A publication can become public again behind the saved cursor.
                retry_rows = db_state.execute(
                    "SELECT hash,host FROM result WHERE server=? "
                    "AND status IN ('retry','not_published') "
                    "AND host<>'' AND retry_at<=? AND (? IS NULL OR hash<=?) "
                    "ORDER BY retry_at LIMIT ?",
                    (origin, time.time(), inventory_through, inventory_through, limit),
                ).fetchall()
                upload_inventory_jobs(retry_rows)
            if restart or checkpoint is None or cursor is not None:
                max_page_size = inventory_page_size or MAX_INVENTORY_PAGE_SIZE
                for _ in range((limit + max_page_size - 1) // max_page_size):
                    remaining = limit - (counts.total() - counts["present_in_inventory"])
                    if remaining <= 0:
                        break
                    page_size = inventory_page_size or min(max_page_size, remaining)
                    params: dict[str, int | str] = {"limit": page_size}
                    if cursor:
                        params["after"] = cursor
                    response = http.get(ARCHIVE_PATH, params=params)
                    if not response.is_success:
                        raise ValueError(f"image_archive_inventory_http_{response.status_code}")
                    rows, next_after = _validate_inventory(
                        response.json(), after=cursor, limit=page_size
                    )
                    processed = cursor
                    jobs = []
                    for row in rows:
                        if inventory_through is not None and row["hash"] > inventory_through:
                            next_after = None
                            break
                        if row["archived"]:
                            counts["present_in_inventory"] += 1
                        elif pending(row["hash"]):
                            if remaining == 0:
                                # The page may include more missing images than the batch budget.
                                next_after = processed
                                break
                            jobs.append((row["hash"], row["host"]))
                            remaining -= 1
                        processed = row["hash"]
                    upload_inventory_jobs(jobs)
                    if (
                        inventory_through is not None
                        and next_after is not None
                        and next_after >= inventory_through
                    ):
                        next_after = None
                    cursor = next_after
                    stats["next_after"] = cursor
                    if not dry_run:
                        db_state.execute(
                            "INSERT OR REPLACE INTO checkpoint VALUES (?,?)",
                            (checkpoint_key, cursor),
                        )
                        db_state.commit()
                    if cursor is None:
                        break
        return {**stats, **counts, **overlap_counts}


def run_archive_command(**options: Any) -> dict[str, int | str | None]:
    try:
        return archive_images(**options)
    except (ValueError, httpx.HTTPError, sqlite3.Error) as error:
        # A transport error can include response URLs. Emit only bounded codes.
        reason = (
            str(error)
            if isinstance(error, ValueError)
            and str(error).startswith(("image_archive_", "invalid_image_"))
            else type(error).__name__
        )
        return {"status": "failed", "reason": reason}


def print_archive_result(summary: dict[str, int | str | None]) -> None:
    print(json.dumps(summary, sort_keys=True))
