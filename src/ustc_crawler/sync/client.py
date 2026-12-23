"""HTTPX client for durable publication batch replay and object uploads."""

from __future__ import annotations

import hashlib
import json
import os
import re
import signal
import sys
import threading
import time
import uuid
from collections import Counter
from collections.abc import Callable, Iterator, Mapping
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

import httpx

from .. import __version__
from ..archive_paths import archive_path
from ..canonicalize import is_video_asset
from ..db.models import Article, SyncBatch, SyncBatchItem, SyncRun
from .backfill import sync_backfill
from .models import (
    MAX_INLINE_OBJECT_SIZE,
    MAX_OBJECT_PLAN_OBJECTS,
    MAX_PUBLICATION_BATCH_ITEMS,
    UPLOAD_CHUNK_SIZE,
    IngestionBatch,
    IngestionBatchResponse,
    PublicationObjectPlanItem,
    PublicationObjectPlanRequest,
    PublicationObjectPlanRequestItem,
    PublicationObjectPlanResponse,
    PublicationObjectUploadResponse,
    PublicationSourceDescriptor,
)
from .outbox import (
    DEFAULT_MAX_BATCH_BYTES,
    BatchObject,
    IngestionOutbox,
    large_video_file,
    sanitize_error_detail,
)

BATCH_ENDPOINT = "/api/ingestion/publications/batches"
OBJECT_PLAN_ENDPOINT = "/api/ingestion/publications/objects/plan"
OBJECT_UPLOAD_PREFIX = "/api/ingestion/publications/objects"
UPLOAD_CHUNK_TIMEOUT = 300.0
MAX_LARGE_OBJECT_UPLOADS = 2
INGESTION_SECRET_ENV = "USTC_CRAWLER_INGESTION_SECRET"
INGESTION_SECRET_HEADER = "X-Publication-Ingestion-Secret"
RETRY_STATUS_CODES = frozenset({408, 429})
RETRYABLE_HTTP_ERRORS = (
    httpx.ConnectError,
    httpx.ReadError,
    httpx.WriteError,
    httpx.TimeoutException,
    httpx.RemoteProtocolError,
)
DEFAULT_OBJECT_CONCURRENCY = 8
MAX_OBJECT_CONCURRENCY = 64
DEFAULT_BATCH_CONCURRENCY = 1
MAX_BATCH_CONCURRENCY = 16
DEFAULT_HTTP_TIMEOUT = 60.0
_STORED_IMAGE_SOURCE_CONFLICT = re.compile(
    r"Image source ([0-9a-f]{64}) does not match its stored URL"
)
SAFE_SERVER_ERROR_CODES = frozenset(
    {
        "bad_request",
        "conflict",
        "forbidden",
        "insufficient_scope",
        "invalid_batch",
        "invalid_request",
        "not_found",
        "publication_ingestion_bad_request",
        "publication_ingestion_conflict",
        "publication_ingestion_forbidden",
        "publication_object_bad_request",
        "publication_object_not_found",
        "publication_object_storage_unavailable",
        "unauthorized",
    }
)


def _upload_blocks(data: bytes) -> Iterator[bytes]:
    """Drop the reference to the part when HTTPX exhausts this request body."""
    for start in range(0, len(data), 64 * 1024):
        yield data[start : start + 64 * 1024]


def _object_chunk_ranges(size: int) -> tuple[tuple[int, int], ...]:
    """Return inclusive byte ranges for sequential 16 MiB object chunks."""

    if size < 0:
        raise ValueError("object size cannot be negative")
    return tuple(
        (offset, min(offset + UPLOAD_CHUNK_SIZE, size) - 1)
        for offset in range(0, size, UPLOAD_CHUNK_SIZE)
    )


def _server_base(server: str) -> str:
    value = server.strip().rstrip("/")
    parsed = urlsplit(value)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.netloc
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("server must be an HTTP(S) origin")
    return f"{parsed.scheme}://{parsed.netloc}"


class SyncClientError(RuntimeError):
    """Base class for safe, non-sensitive sync client errors."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


class SyncTransientError(SyncClientError):
    """A failure that can be retried by a later sync invocation."""


class SyncPermanentError(SyncClientError):
    """A response or local invariant failure that must be reported."""

    def __init__(self, code: str, detail: str | None = None) -> None:
        self.detail = detail
        super().__init__(code)


class SyncProtocolError(SyncPermanentError):
    """A strict response did not match the expected server contract."""


class StoredImageSourceConflictError(SyncPermanentError):
    """The atomic batch POST rejected an image source stored under a different URL."""

    def __init__(self, image_key: str, detail: str | None) -> None:
        self.image_key = image_key
        super().__init__("http_400", detail)


class ImmutableObjectChangedError(SyncPermanentError):
    """A local spool file no longer matches its persisted manifest."""


def ingestion_secret_from_environment(
    environ: Mapping[str, str] | None = None,
) -> str:
    """Read the machine credential without exposing its value in errors."""

    values = os.environ if environ is None else environ
    secret = values.get(INGESTION_SECRET_ENV)
    if not isinstance(secret, str) or not secret.strip():
        raise SyncClientError("missing_ingestion_secret")
    return secret


@dataclass(frozen=True, slots=True)
class SyncOptions:
    batch_size: int = 50
    max_payload_bytes: int = DEFAULT_MAX_BATCH_BYTES
    producer_version: str = f"ustc-public-site-crawler/{__version__}"
    max_batches: int = 0
    max_retries: int = 3
    max_backoff: float = 30.0
    object_concurrency: int = DEFAULT_OBJECT_CONCURRENCY
    batch_concurrency: int = DEFAULT_BATCH_CONCURRENCY
    missing_only: bool = False
    additional_sources: tuple[PublicationSourceDescriptor, ...] = ()
    defer_new_large_attachments: bool = False


@dataclass(frozen=True, slots=True)
class DeliveryResult:
    """Durable result of processing one batch."""

    status: str
    accepted: int
    rejected: int


def _json_bytes(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode(
        "utf-8"
    )


def _error_code(response: httpx.Response) -> str:
    try:
        value = response.json()
    except ValueError:
        value = None
    if isinstance(value, dict):
        error = value.get("error")
        if isinstance(error, str) and error in SAFE_SERVER_ERROR_CODES:
            return error
    return f"http_{response.status_code}"


def _retry_after(response: httpx.Response, now: Callable[[], float]) -> float | None:
    value = response.headers.get("Retry-After")
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        try:
            target = parsedate_to_datetime(value)
            if target.tzinfo is None:
                # HTTP-dates are always GMT; a naive parse must be read as
                # UTC, not as local time.
                target = target.replace(tzinfo=UTC)
            return max(0.0, target.timestamp() - now())
        except (TypeError, ValueError, OverflowError):
            return None


def _error_detail(response: httpx.Response, *, secret: str) -> str | None:
    """Extract a bounded, flattened, secret-redacted excerpt of an error body.

    The ingestion server explains validation failures (e.g. zod issues) in
    the response body; persisting a sanitized excerpt makes a rejected batch
    diagnosable without replaying it.  The machine secret should never appear
    in a server response, but any occurrence is defensively redacted.
    """

    try:
        text = response.text
    except (UnicodeDecodeError, ValueError):
        return None
    if secret:
        text = text.replace(secret, "[redacted]")
    return sanitize_error_detail(text) or None


class IngestionSyncClient:
    """Replay immutable outbox batches with a machine service credential."""

    def __init__(
        self,
        database: Any,
        data_dir: str | Path,
        server: str,
        ingestion_secret: str,
        *,
        archive_database: Any | None = None,
        http_client: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
        now: Callable[[], float] = time.time,
    ) -> None:
        if not isinstance(ingestion_secret, str) or not ingestion_secret.strip():
            raise ValueError("ingestion secret must not be empty")
        self.database = database
        self.archive_database = archive_database or database
        self.data_dir = Path(data_dir)
        self.server = _server_base(server)
        self._ingestion_secret = ingestion_secret
        # Do not forward the machine secret through an unexpected redirect.
        self.http = http_client or httpx.Client(
            timeout=DEFAULT_HTTP_TIMEOUT,
            follow_redirects=False,
        )
        self._owns_http = http_client is None
        self._sleep = sleep
        self._now = now
        self._stop_requested = threading.Event()
        self.outbox = IngestionOutbox(database)

    def close(self) -> None:
        if self._owns_http:
            self.http.close()

    def sync(
        self,
        *,
        options: SyncOptions | None = None,
        run_id: str | None = None,
    ) -> dict[str, int | str]:
        """Deliver pending batches, replaying persisted batches before claiming new work."""

        options = options or SyncOptions()
        if options.batch_size < 1 or options.batch_size > MAX_PUBLICATION_BATCH_ITEMS:
            raise ValueError(f"batch size must be between 1 and {MAX_PUBLICATION_BATCH_ITEMS}")
        if options.max_payload_bytes < 1:
            raise ValueError("max payload bytes must be positive")
        if options.max_payload_bytes > DEFAULT_MAX_BATCH_BYTES:
            raise ValueError(f"max payload bytes cannot exceed {DEFAULT_MAX_BATCH_BYTES}")
        if options.max_batches < 0:
            raise ValueError("max batches cannot be negative")
        if options.max_retries < 0:
            raise ValueError("max retries cannot be negative")
        if options.max_backoff < 0:
            raise ValueError("max backoff cannot be negative")
        if not 1 <= options.object_concurrency <= MAX_OBJECT_CONCURRENCY:
            raise ValueError(f"object concurrency must be between 1 and {MAX_OBJECT_CONCURRENCY}")
        if not 1 <= options.batch_concurrency <= MAX_BATCH_CONCURRENCY:
            raise ValueError(f"batch concurrency must be between 1 and {MAX_BATCH_CONCURRENCY}")
        self._stop_requested.clear()
        client_run_id = run_id or uuid.uuid4().hex
        previous_failed_events = self.outbox.failed_event_count()
        failed_backlog = self.outbox.failed_backlog_count()
        self._start_run(client_run_id)
        summary: dict[str, int | str] = {
            "runId": client_run_id,
            "batches": 0,
            "replayed": 0,
            "created": 0,
            "acked": 0,
            "failed": 0,
            "failed_events": 0,
            "failed_backlog": failed_backlog,
            "rejected": 0,
            "pending": 0,
            "items": 0,
        }
        deferred_large_events: set[str] | None = None
        if options.defer_new_large_attachments:
            deferred_large_events = set()
            summary["deferred_large_attachment_batches"] = 0
        interrupted = False
        unexpected: BaseException | None = None
        pending_replays: list[SyncBatch] = []
        replay_index = 0
        new_batches_exhausted = False
        in_flight: dict[Future[DeliveryResult], tuple[int, str]] = {}
        sequence = 0

        def can_claim() -> bool:
            return not options.max_batches or int(summary["batches"]) < options.max_batches

        def log_progress(batch_id: str, outcome: str) -> None:
            print(
                f"sync batch {batch_id}: {outcome}"
                f" acked={summary['acked']} failed={summary['failed']}"
                f" pending={summary['pending']}",
                file=sys.stderr,
                flush=True,
            )

        previous_sigterm: Any = None
        if threading.current_thread() is threading.main_thread():
            # Stop worker loops as well as new claims. A batch can contain
            # minutes of archive reads, upload windows and HTTP retries.
            def _sigterm_interrupt(_signum: int, _frame: Any) -> None:
                nonlocal interrupted
                interrupted = True
                self._stop_requested.set()

            previous_sigterm = signal.signal(signal.SIGTERM, _sigterm_interrupt)

        def record_claim(batch: IngestionBatch, *, replayed: bool) -> None:
            nonlocal sequence
            summary["batches"] = int(summary["batches"]) + 1
            summary["items"] = int(summary["items"]) + len(batch.items)
            if replayed:
                summary["replayed"] = int(summary["replayed"]) + 1
            else:
                summary["created"] = int(summary["created"]) + 1
            future = executor.submit(self._deliver, batch, options, object_executor)
            in_flight[future] = (sequence, batch.batch_id)
            sequence += 1

        def process_completed(done: set[Future[DeliveryResult]]) -> None:
            nonlocal interrupted, unexpected
            for future in sorted(done, key=lambda item: in_flight[item][0]):
                _sequence, batch_id = in_flight.pop(future)
                try:
                    delivery = future.result()
                except SyncPermanentError as exc:
                    # A permanently rejected batch is terminal for that batch
                    # only; it must not poison the rest of the run, or a single
                    # undeliverable batch would block the queue forever.
                    summary["failed"] = int(summary["failed"]) + 1
                    log_progress(batch_id, f"failed:{exc.code}")
                except SyncTransientError as exc:
                    summary["pending"] = int(summary["pending"]) + 1
                    interrupted = True
                    log_progress(batch_id, f"pending:{exc.code}")
                except BaseException as exc:
                    # Preserve the existing propagation behavior for unexpected
                    # failures, while allowing already-claimed batches to finish
                    # and remain resumable before the exception is re-raised.
                    if unexpected is None:
                        unexpected = exc
                    interrupted = True
                    log_progress(batch_id, f"error:{type(exc).__name__}")
                else:
                    self._record_delivery(summary, delivery)
                    log_progress(batch_id, delivery.status)

        try:
            pending_replays = self.outbox.pending_batches()
            # A single upload pool bounds both object reads and HTTP uploads
            # across all batch workers. Close it after batch workers drain.
            with (
                ThreadPoolExecutor(
                    max_workers=options.object_concurrency,
                    thread_name_prefix="ustc-sync-object",
                ) as object_executor,
                ThreadPoolExecutor(
                    max_workers=options.batch_concurrency,
                    thread_name_prefix="ustc-sync-batch",
                ) as executor,
            ):
                # Replay every persisted batch before claiming any new work.
                # Claims happen only in this coordinator thread; each worker
                # receives an immutable batch and opens its own DB sessions.
                while (
                    not interrupted
                    and can_claim()
                    and (replay_index < len(pending_replays) or in_flight)
                ):
                    while (
                        not interrupted
                        and can_claim()
                        and replay_index < len(pending_replays)
                        and len(in_flight) < options.batch_concurrency
                    ):
                        pending = pending_replays[replay_index]
                        replay_index += 1
                        try:
                            batch = self.outbox.build_batch(
                                run_id=client_run_id,
                                batch_id=pending.id,
                                producer_version=options.producer_version,
                                observed_at=datetime.now()
                                .astimezone()
                                .isoformat(timespec="seconds"),
                                limit=options.batch_size,
                                max_payload_bytes=options.max_payload_bytes,
                                missing_only=options.missing_only,
                            )
                        except Exception:
                            # One unrebuildable persisted batch (e.g. a legacy
                            # batch above the protocol item limit) must not
                            # abort the run and wedge every later replay.
                            self.outbox.mark_batch(pending.id, status="failed")
                            self.outbox.mark_batch_error(pending.id, "batch_rebuild_error")
                            summary["failed"] = int(summary["failed"]) + 1
                            log_progress(pending.id, "failed:batch_rebuild_error")
                            continue
                        if batch is not None:
                            if (
                                deferred_large_events is not None
                                and self.outbox.batch_has_new_large_attachments(batch)
                            ):
                                summary["deferred_large_attachment_batches"] = (
                                    int(summary["deferred_large_attachment_batches"]) + 1
                                )
                                log_progress(batch.batch_id, "deferred_large_attachments")
                                continue
                            record_claim(batch, replayed=True)
                    if in_flight:
                        done, _ = wait(tuple(in_flight), return_when=FIRST_COMPLETED)
                        process_completed(done)

                # Only after all replay work has completed may new batches be
                # claimed.  This keeps replay-first ordering strict even when
                # the configured batch concurrency is greater than one.
                remaining = {source.id: source for source in options.additional_sources}
                while not interrupted and can_claim() and not new_batches_exhausted:
                    while (
                        not interrupted
                        and can_claim()
                        and len(in_flight) < options.batch_concurrency
                    ):
                        batch = self.outbox.build_batch(
                            run_id=client_run_id,
                            batch_id=uuid.uuid4().hex,
                            producer_version=options.producer_version,
                            observed_at=datetime.now().astimezone().isoformat(timespec="seconds"),
                            limit=options.batch_size,
                            max_payload_bytes=options.max_payload_bytes,
                            missing_only=options.missing_only,
                            additional_sources=remaining.values(),
                            deferred_large_events=deferred_large_events,
                        )
                        if batch is None:
                            new_batches_exhausted = True
                            break
                        for source in batch.sources:
                            if remaining.get(source.id) == source:
                                del remaining[source.id]
                        record_claim(batch, replayed=False)
                    if in_flight:
                        done, _ = wait(tuple(in_flight), return_when=FIRST_COMPLETED)
                        process_completed(done)
                    elif not interrupted:
                        break

                # A failure stops further claims but never abandons batches
                # already submitted to workers.  Drain the executor so every
                # in-flight batch records its durable result before the run is
                # finalized.
                while in_flight:
                    done, _ = wait(tuple(in_flight), return_when=FIRST_COMPLETED)
                    process_completed(done)
        except BaseException as exc:
            if unexpected is None:
                unexpected = exc
            interrupted = True
        finally:
            if previous_sigterm is not None:
                signal.signal(signal.SIGTERM, previous_sigterm)
            if self._stop_requested.is_set():
                print(
                    "sync interrupted by SIGTERM; active work stopped", file=sys.stderr, flush=True
                )
            summary["failed_events"] = self.outbox.failed_event_count() - previous_failed_events
            if deferred_large_events is not None:
                summary["deferred_large_attachment_events"] = len(deferred_large_events)
            summary["status"] = "partial" if interrupted else "completed"
            summary["failed_backlog"] = self.outbox.failed_backlog_count()
            summary["health"] = (
                "degraded"
                if interrupted
                or int(summary["failed"])
                or int(summary["failed_events"])
                or int(summary["pending"])
                else "healthy"
            )
            self._finish_run(
                client_run_id,
                status=str(summary["status"]),
                batches=int(summary["batches"]),
                items=int(summary["items"]),
                errors=int(summary["failed"]) + int(summary["failed_events"]),
            )
        if unexpected is not None:
            raise unexpected
        return summary

    @staticmethod
    def _record_delivery(summary: dict[str, int | str], delivery: DeliveryResult) -> None:
        summary["rejected"] = int(summary.get("rejected", 0)) + delivery.rejected
        if delivery.status == "acked":
            summary["acked"] = int(summary["acked"]) + 1
        else:
            summary["failed"] = int(summary["failed"]) + 1

    def _deliver(
        self, batch: IngestionBatch, options: SyncOptions, object_executor: ThreadPoolExecutor
    ) -> DeliveryResult:
        self.outbox.mark_batch(batch.batch_id, status="uploading")
        try:
            response = self._post_batch(batch, options)
            accepted_identities, rejected_identities, unchanged_identities = (
                self._result_identities(batch, response)
            )
            accepted_item_keys = self.outbox.batch_item_keys(
                batch.batch_id,
                accepted_identities,
            )
            # The server re-registers object claims for "unchanged" items and
            # reports which of their objects are missing bytes in R2
            # (objectsNeedingUpload); only unchanged items without that field
            # have all bytes delivered already.
            unchanged_needs: dict[tuple[str, str, str], set[tuple[str, str]]] = {}
            for item in response.results:
                if item.status == "unchanged" and item.objects_needing_upload:
                    identity = (item.source_id, item.canonical_url, item.revision_hash)
                    unchanged_needs[identity] = {
                        (obj.kind, obj.sha256) for obj in item.objects_needing_upload
                    }
            upload_item_keys = accepted_item_keys - self.outbox.batch_item_keys(
                batch.batch_id,
                unchanged_identities,
            )
            partial_item_keys = self.outbox.batch_item_keys(
                batch.batch_id,
                set(unchanged_needs),
            )
            needed_objects = set().union(*unchanged_needs.values()) if unchanged_needs else set()
            self._upload_objects(
                batch.batch_id,
                item_keys=upload_item_keys,
                partial_item_keys=partial_item_keys,
                needed_objects=needed_objects,
                options=options,
                executor=object_executor,
            )
            status = self.outbox.mark_batch_results(
                batch.batch_id,
                accepted_identities=accepted_identities,
                rejected_identities=rejected_identities,
                response_json=self._safe_response_json(response),
            )
            return DeliveryResult(status, len(accepted_identities), len(rejected_identities))
        except SyncPermanentError as exc:
            if isinstance(exc, StoredImageSourceConflictError) and (
                rejected := self.outbox.isolate_image_source_conflict(batch, exc.image_key)
            ):
                return DeliveryResult("failed", 0, rejected)
            self.outbox.mark_batch(batch.batch_id, status="failed")
            self.outbox.mark_batch_error(batch.batch_id, exc.code, detail=exc.detail or "")
            raise
        except SyncTransientError as exc:
            self.outbox.mark_batch_error(batch.batch_id, exc.code)
            raise

    @staticmethod
    def _result_identities(
        batch: IngestionBatch,
        response: IngestionBatchResponse,
    ) -> tuple[set[tuple[str, str, str]], set[tuple[str, str, str]], set[tuple[str, str, str]]]:
        expected = Counter(
            (item.source_id, item.canonical_url, item.revision_hash) for item in batch.items
        )
        returned = Counter(
            (item.source_id, item.canonical_url, item.revision_hash) for item in response.results
        )
        if returned != expected:
            raise SyncProtocolError("batch_result_membership_mismatch")
        statuses: dict[tuple[str, str, str], set[str]] = {}
        for item in response.results:
            identity = (item.source_id, item.canonical_url, item.revision_hash)
            statuses.setdefault(identity, set()).add(item.status)
        if any(len(values) != 1 for values in statuses.values()):
            raise SyncProtocolError("batch_result_duplicate_status")
        rejected = {identity for identity, values in statuses.items() if "rejected" in values}
        accepted = set(statuses) - rejected
        unchanged = {identity for identity, values in statuses.items() if "unchanged" in values}
        return accepted, rejected, unchanged

    @staticmethod
    def _safe_response_json(response: IngestionBatchResponse) -> str:
        """Persist response identity/status without arbitrary server errors."""

        value = {
            "batchId": response.batch_id,
            "clientRunId": response.client_run_id,
            "payloadDigest": response.payload_digest,
            "results": [
                {
                    "sourceId": item.source_id,
                    "canonicalUrl": item.canonical_url,
                    "revisionHash": item.revision_hash,
                    "status": item.status,
                    "publicationId": item.publication_id,
                    "revisionId": item.revision_id,
                }
                for item in response.results
            ],
        }
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))

    def _post_batch(self, batch: IngestionBatch, options: SyncOptions) -> IngestionBatchResponse:
        response = self._api_request(
            "POST",
            BATCH_ENDPOINT,
            options=options,
            headers={
                "Content-Type": "application/json",
                "Idempotency-Key": batch.batch_id,
            },
            content=batch.payload_bytes(),
        )
        if response.status_code == 400:
            try:
                value = response.json()
            except ValueError:
                value = None
            if (
                isinstance(value, dict)
                and value.keys() == {"error"}
                and isinstance(value["error"], str)
                and (match := _STORED_IMAGE_SOURCE_CONFLICT.fullmatch(value["error"]))
            ):
                raise StoredImageSourceConflictError(
                    match[1], _error_detail(response, secret=self._ingestion_secret)
                )
        self._require_success(response)
        try:
            parsed = IngestionBatchResponse.model_validate(response.json())
        except (ValueError, TypeError) as exc:
            raise SyncProtocolError("invalid_batch_response") from exc
        if parsed.batch_id != batch.batch_id or parsed.client_run_id != batch.client_run_id:
            raise SyncProtocolError("batch_response_identity_mismatch")
        if parsed.payload_digest != batch.payload_sha256():
            raise SyncProtocolError("batch_response_digest_mismatch")
        return parsed

    def _upload_objects(
        self,
        batch_id: str,
        *,
        item_keys: set[str],
        options: SyncOptions,
        executor: ThreadPoolExecutor,
        partial_item_keys: set[str] | None = None,
        needed_objects: set[tuple[str, str]] | None = None,
    ) -> None:
        self._raise_if_stopping()
        entries = list(self.outbox.batch_object_entries(batch_id, item_keys=item_keys))
        if partial_item_keys:
            needed = needed_objects or set()
            # Unchanged items contribute only the objects the server reported
            # as missing bytes; everything else is already in R2.
            entries.extend(
                entry
                for entry in self.outbox.batch_object_entries(
                    batch_id,
                    item_keys=partial_item_keys,
                )
                if (entry.manifest.kind, entry.manifest.sha256) in needed
            )
            available = {(manifest.kind, manifest.sha256) for _, manifest in entries}
            if not needed <= available:
                # Fail closed rather than ack while the server still lacks
                # bytes the local outbox cannot supply.
                raise SyncProtocolError("objects_needing_upload_mismatch")
        manifest_groups: dict[tuple[str, str], list[BatchObject]] = {}
        for entry in entries:
            manifest = entry.manifest
            key = (manifest.kind, manifest.sha256)
            group = manifest_groups.setdefault(key, [])
            if group:
                previous = group[0].manifest
                # Link metadata and MIME aliases may differ between pages.
                # The digest and size identify the immutable bytes; the
                # server's first stored MIME remains authoritative.
                if previous.size != manifest.size:
                    raise SyncProtocolError("duplicate_object_manifest")
            group.append(entry)
        if not manifest_groups:
            return
        object_items = [
            PublicationObjectPlanRequestItem(kind=kind, sha256=sha256)
            for kind, sha256 in sorted(manifest_groups)
        ]
        for start in range(0, len(object_items), MAX_OBJECT_PLAN_OBJECTS):
            self._raise_if_stopping()
            chunk = object_items[start : start + MAX_OBJECT_PLAN_OBJECTS]
            # Worker upload URLs are stable and authenticated by the machine
            # credential. Plan each object once, including already-present ones.
            planned = self._plan_objects(batch_id, chunk, options)
            missing = sorted(
                (key, item) for key, item in planned.items() if item.status == "upload_required"
            )
            window_size = options.object_concurrency
            if any(
                manifest_groups[key][0].manifest.size > MAX_INLINE_OBJECT_SIZE for key, _ in missing
            ):
                window_size = min(window_size, MAX_LARGE_OBJECT_UPLOADS)
            for window_start in range(0, len(missing), window_size):
                self._raise_if_stopping()
                window = missing[window_start : window_start + window_size]
                pending = [
                    executor.submit(
                        self._upload_object, batch_id, item, manifest_groups[key], options
                    )
                    for key, item in window
                ]
                try:
                    # Preserve deterministic error selection in plan order.
                    for future in pending:
                        future.result()
                except BaseException:
                    for future in pending:
                        future.cancel()
                    # The executor is shared: drain this batch's running work
                    # before recording its failure, without stopping other batches.
                    wait(pending)
                    raise

    def _plan_objects(
        self,
        batch_id: str,
        object_items: list[PublicationObjectPlanRequestItem],
        options: SyncOptions,
    ) -> dict[tuple[str, str], PublicationObjectPlanItem]:
        request = PublicationObjectPlanRequest(batchId=batch_id, objects=object_items)
        plan_response = self._api_request(
            "POST",
            OBJECT_PLAN_ENDPOINT,
            options=options,
            headers={"Content-Type": "application/json"},
            content=_json_bytes(request.model_dump(by_alias=True, mode="json")),
        )
        self._require_success(plan_response)
        try:
            plan = PublicationObjectPlanResponse.model_validate(plan_response.json())
        except (ValueError, TypeError) as exc:
            raise SyncProtocolError("invalid_object_plan_response") from exc
        if plan.batch_id != batch_id:
            raise SyncProtocolError("object_plan_identity_mismatch")
        expected = {(item.kind, item.sha256) for item in object_items}
        planned: dict[tuple[str, str], PublicationObjectPlanItem] = {}
        for item in plan.objects:
            key = (item.kind, item.sha256)
            if key in planned or key not in expected:
                raise SyncProtocolError("object_plan_membership_mismatch")
            planned[key] = item
        if set(planned) != expected:
            raise SyncProtocolError("object_plan_membership_mismatch")
        return planned

    def _upload_object(
        self,
        batch_id: str,
        item: PublicationObjectPlanItem,
        entries: list[BatchObject],
        options: SyncOptions,
    ) -> None:
        self._raise_if_stopping()
        if item.status == "already_present":
            return
        if item.upload_url is None:
            raise SyncProtocolError("object_upload_url_missing")
        upload_path = "/".join(
            [
                OBJECT_UPLOAD_PREFIX,
                quote(batch_id, safe="-_.!~*'()"),
                quote(item.kind, safe="-_.!~*'()"),
                quote(item.sha256, safe="-_.!~*'()"),
            ]
        )
        expected_upload_url = f"{self.server}{upload_path}"
        if item.upload_url != expected_upload_url:
            raise SyncProtocolError("object_upload_url_mismatch")
        if entries[0].manifest.size <= MAX_INLINE_OBJECT_SIZE:
            # Preserve the established one-request upload for ordinary objects.
            body = self._object_bytes(entries[0], batch_id=batch_id)
            for entry in entries[1:]:
                self._object_bytes(entry, batch_id=batch_id)
            upload = self._api_request(
                "PUT",
                upload_path,
                options=options,
                headers=item.required_headers.model_dump(by_alias=True, mode="json"),
                content=body,
            )
            upload_response = self._parse_upload_response(upload, batch_id, item)
            if upload_response.status != "linked":
                raise SyncProtocolError("unexpected_partial_small_object")
            return

        manifest = entries[0].manifest
        paths = [self._verified_object_path(entry) for entry in entries]
        for entry, path in zip(entries, paths, strict=True):
            local = entry.manifest
            if local.kind in {"asset", "media"} and (
                is_video_asset("", item.required_headers.content_type)
                or large_video_file(
                    path,
                    local.size,
                    local.content_type,
                    source_url=local.source_url or "",
                    filename=local.filename or path.name,
                )
            ):
                raise SyncProtocolError("large_video_source_only")
            self._verify_object_path(path, manifest.sha256, manifest.size)
        try:
            handle = paths[0].open("rb")
        except OSError as exc:
            raise ImmutableObjectChangedError("immutable_object_changed") from exc
        with handle:
            for offset, end in _object_chunk_ranges(manifest.size):
                self._raise_if_stopping()
                try:
                    chunk = handle.read(end - offset + 1)
                except OSError as exc:
                    raise ImmutableObjectChangedError("immutable_object_changed") from exc
                if len(chunk) != end - offset + 1:
                    raise ImmutableObjectChangedError("immutable_object_changed")
                headers = {
                    "Content-Type": item.required_headers.content_type,
                    "Content-Length": str(len(chunk)),
                    "Content-Range": f"bytes {offset}-{end}/{manifest.size}",
                    "X-Publication-Chunk-Sha256": hashlib.sha256(chunk).hexdigest(),
                }
                upload = self._api_request(
                    "PUT",
                    upload_path,
                    options=options,
                    headers=headers,
                    content=chunk,
                    timeout=UPLOAD_CHUNK_TIMEOUT,
                )
                upload_response = self._parse_upload_response(upload, batch_id, item)
                if upload_response.status == "linked":
                    if end + 1 != manifest.size:
                        raise SyncProtocolError("premature_object_upload_ack")
                    return
                if end + 1 == manifest.size or upload_response.next_offset != end + 1:
                    raise SyncProtocolError("object_upload_offset_mismatch")

    def _parse_upload_response(
        self,
        response: httpx.Response,
        batch_id: str,
        item: PublicationObjectPlanItem,
    ) -> PublicationObjectUploadResponse:
        self._require_success(response)
        try:
            parsed = PublicationObjectUploadResponse.model_validate(response.json())
        except (ValueError, TypeError) as exc:
            raise SyncProtocolError("invalid_object_upload_response") from exc
        if parsed.batch_id != batch_id or parsed.kind != item.kind or parsed.sha256 != item.sha256:
            raise SyncProtocolError("object_upload_identity_mismatch")
        if response.status_code != (202 if parsed.status == "partial" else 200):
            raise SyncProtocolError("object_upload_status_mismatch")
        return parsed

    def _verified_object_path(self, entry: BatchObject) -> Path:
        self._raise_if_stopping()
        path = archive_path(self.data_dir, entry.manifest.local_path)
        if not path.is_file():
            raise ImmutableObjectChangedError("immutable_object_changed")
        return path

    def _verify_object_path(self, path: Path, expected_sha: str, expected_size: int) -> None:
        digest = hashlib.sha256()
        size = 0
        try:
            with path.open("rb") as handle:
                while chunk := handle.read(1024 * 1024):
                    self._raise_if_stopping()
                    size += len(chunk)
                    digest.update(chunk)
        except OSError as exc:
            raise ImmutableObjectChangedError("immutable_object_changed") from exc
        if size != expected_size or digest.hexdigest() != expected_sha:
            raise ImmutableObjectChangedError("immutable_object_changed")

    def _object_bytes(self, entry: BatchObject, *, batch_id: str) -> bytes:
        self._raise_if_stopping()
        manifest = entry.manifest
        try:
            body = archive_path(self.data_dir, manifest.local_path).read_bytes()
        except OSError:
            return self._archived_object_bytes(entry, batch_id=batch_id)
        if len(body) != manifest.size or hashlib.sha256(body).hexdigest() != manifest.sha256:
            raise ImmutableObjectChangedError("immutable_object_changed")
        return body

    def _archived_object_bytes(self, entry: BatchObject, *, batch_id: str) -> bytes:
        """Recover exact body bytes only from articles belonging to this batch.

        The shared state carries the archive database without the object spool.
        Batch membership and article URL both have primary-key indexes, so each
        recovery reads at most the batch's article bodies, never the full archive.
        Historical bodies that no longer match still fail immutable verification.
        Recovered bytes remain bounded to the active upload window.
        """
        self._raise_if_stopping()
        item_key, manifest = entry
        if manifest.kind not in ("body_html", "body_markdown"):
            raise ImmutableObjectChangedError("immutable_object_changed")
        from sqlalchemy import select

        from ..models import sanitize_text

        column = getattr(Article, manifest.kind)
        # SQLite streams UNION ALL without sorting the batch's full body text.
        # Prefer the owner, then consider byte-identical copies if it has changed.
        if self.archive_database is self.database:
            members = (
                select(column)
                .select_from(SyncBatchItem)
                .join(Article, Article.url == SyncBatchItem.canonical_url)
                .where(SyncBatchItem.batch_id == batch_id, column.is_not(None))
            )
            statement = members.where(SyncBatchItem.item_key == item_key).union_all(
                members.where(SyncBatchItem.item_key != item_key)
            )
        else:
            with self.database.session_factory() as session:
                urls = dict(
                    session.execute(
                        select(SyncBatchItem.item_key, SyncBatchItem.canonical_url).where(
                            SyncBatchItem.batch_id == batch_id
                        )
                    ).all()
                )
            owner = urls.pop(item_key, None)
            bodies = select(column).where(column.is_not(None))
            statement = bodies.where(Article.url.in_(urls.values()))
            if owner is not None:
                statement = bodies.where(Article.url == owner).union_all(statement)

        with self.archive_database.session_factory() as session:
            for value in session.scalars(statement.execution_options(yield_per=1)):
                self._raise_if_stopping()
                candidate = sanitize_text(str(value)).encode("utf-8")
                if len(candidate) != manifest.size:
                    continue
                if hashlib.sha256(candidate).hexdigest() == manifest.sha256:
                    return candidate
        self._raise_if_stopping()
        raise ImmutableObjectChangedError("immutable_object_changed")

    def _raise_if_stopping(self) -> None:
        if self._stop_requested.is_set():
            raise SyncTransientError("sync_interrupted")

    def _wait_before_retry(self, delay: float) -> None:
        self._raise_if_stopping()
        if self._sleep is time.sleep:
            self._stop_requested.wait(delay)
        else:
            self._sleep(delay)
        self._raise_if_stopping()

    def _api_request(
        self,
        method: str,
        path: str,
        *,
        options: SyncOptions,
        headers: dict[str, str],
        **kwargs: Any,
    ) -> httpx.Response:
        request_headers = {
            **headers,
            INGESTION_SECRET_HEADER: self._ingestion_secret,
        }
        return self._request(
            method,
            f"{self.server}{path}",
            options=options,
            headers=request_headers,
            **kwargs,
        )

    def _request(
        self,
        method: str,
        url: str,
        *,
        options: SyncOptions,
        headers: dict[str, str],
        **kwargs: Any,
    ) -> httpx.Response:
        content = kwargs.get("content")
        stream_upload = (
            method == "PUT" and isinstance(content, bytes) and len(content) >= 1024 * 1024
        )
        if stream_upload:
            headers = {**headers, "Content-Length": str(len(content))}
        for attempt in range(options.max_retries + 1):
            self._raise_if_stopping()
            if stream_upload:
                # Responses can keep their request alive until cyclic GC. A
                # fresh generator releases its buffer at EOF, while still
                # replaying identical bytes on a retry of this part.
                kwargs["content"] = _upload_blocks(content)
            try:
                response = self.http.request(method, url, headers=headers, **kwargs)
            except RETRYABLE_HTTP_ERRORS as exc:
                if attempt >= options.max_retries:
                    raise SyncTransientError("network_error") from exc
                self._wait_before_retry(min(options.max_backoff, 2**attempt))
                continue
            if response.status_code in RETRY_STATUS_CODES or response.status_code >= 500:
                if attempt >= options.max_retries:
                    raise SyncTransientError(f"retry_exhausted_http_{response.status_code}")
                delay = _retry_after(response, self._now)
                self._wait_before_retry(
                    min(options.max_backoff, delay if delay is not None else 2**attempt)
                )
                continue
            return response

    def _require_success(self, response: httpx.Response) -> None:
        if 200 <= response.status_code < 300:
            return
        if 300 <= response.status_code < 400:
            # follow_redirects=False: a redirect means the endpoint moved
            # (or an auth gateway intercepted). Spinning on it retried the
            # same batch forever, so fail it terminally with a safe code.
            raise SyncPermanentError("http_redirect")
        if 400 <= response.status_code < 500:
            raise SyncPermanentError(
                _error_code(response),
                detail=_error_detail(response, secret=self._ingestion_secret),
            )
        raise SyncTransientError(f"http_{response.status_code}")

    def _start_run(self, run_id: str) -> None:
        with self.database.session_factory.begin() as session:
            if session.get(SyncRun, run_id) is None:
                session.add(
                    SyncRun(
                        id=run_id,
                        started_at=datetime.now().astimezone().isoformat(timespec="seconds"),
                        mode="sync",
                        status="running",
                    )
                )

    def _finish_run(
        self,
        run_id: str,
        *,
        status: str,
        batches: int,
        items: int,
        errors: int,
    ) -> None:
        with self.database.session_factory.begin() as session:
            run = session.get(SyncRun, run_id)
            if run is None:
                return
            run.finished_at = datetime.now().astimezone().isoformat(timespec="seconds")
            run.status = status
            run.pages = batches
            run.articles = items
            run.errors = errors


SyncClient = IngestionSyncClient


__all__ = [
    "BATCH_ENDPOINT",
    "DEFAULT_OBJECT_CONCURRENCY",
    "DEFAULT_BATCH_CONCURRENCY",
    "DEFAULT_HTTP_TIMEOUT",
    "MAX_BATCH_CONCURRENCY",
    "MAX_OBJECT_CONCURRENCY",
    "OBJECT_UPLOAD_PREFIX",
    "OBJECT_PLAN_ENDPOINT",
    "INGESTION_SECRET_ENV",
    "INGESTION_SECRET_HEADER",
    "ImmutableObjectChangedError",
    "IngestionSyncClient",
    "ingestion_secret_from_environment",
    "SyncClient",
    "SyncClientError",
    "SyncOptions",
    "SyncPermanentError",
    "SyncProtocolError",
    "SyncTransientError",
    "sync_backfill",
]
