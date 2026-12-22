from __future__ import annotations

import hashlib
import json
import os
import signal
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx
from pydantic import ValidationError
from sqlalchemy import event, func, select

from ustc_crawler.canonicalize import MAX_ARCHIVED_VIDEO_BYTES
from ustc_crawler.cli import build_parser
from ustc_crawler.db.models import Media, SyncBatch, SyncBatchItem, SyncOutbox, SyncRun
from ustc_crawler.models import ArticleDocument, ImageRef, SourceConfig, sanitize_text
from ustc_crawler.store import Store
from ustc_crawler.sync.client import (
    DEFAULT_BATCH_CONCURRENCY,
    DEFAULT_HTTP_TIMEOUT,
    INGESTION_SECRET_HEADER,
    MAX_BATCH_CONCURRENCY,
    MAX_OBJECT_CONCURRENCY,
    DeliveryResult,
    IngestionSyncClient,
    SyncClientError,
    SyncOptions,
    SyncProtocolError,
    SyncTransientError,
    _object_chunk_ranges,
    ingestion_secret_from_environment,
    sync_backfill,
)
from ustc_crawler.sync.models import (
    MAX_OBJECT_PLAN_OBJECTS,
    IngestionBatch,
    IngestionBatchResponse,
    IngestionItemResult,
    LocalObjectManifest,
    PublicationObjectPlanItem,
    PublicationSourceDescriptor,
    build_ingestion_batch,
    build_publication,
)
from ustc_crawler.sync.outbox import (
    BatchObject,
    IngestionOutbox,
    spool_article_objects,
    spool_bytes,
    spool_file,
    wire_manifest,
)


class SyncClientTests(unittest.TestCase):
    server = "https://ingest.example.test"
    ingestion_secret = "machine-ingestion-secret"

    def test_maximum_object_uses_128_chunks_with_a_short_final_range(self) -> None:
        ranges = _object_chunk_ranges(2**31 - 1)
        self.assertEqual(len(ranges), 128)
        self.assertEqual(ranges[0], (0, 16 * 1024 * 1024 - 1))
        self.assertEqual(ranges[-1], (127 * 16 * 1024 * 1024, 2**31 - 2))
        self.assertEqual(ranges[-1][1] - ranges[-1][0] + 1, 16 * 1024 * 1024 - 1)

    def test_large_asset_uploads_verified_chunks_and_retries_the_same_range(self) -> None:
        upload_requests: list[httpx.Request] = []
        retried = False
        total = 32 * 1024 * 1024 + 1

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal retried
            upload_requests.append(request)
            self.assertEqual(request.headers[INGESTION_SECRET_HEADER], self.ingestion_secret)
            start, end = map(
                int, request.headers["content-range"].split(" ")[1].split("/")[0].split("-")
            )
            self.assertEqual(int(request.headers["content-length"]), len(request.content))
            self.assertEqual(
                request.headers["x-publication-chunk-sha256"],
                hashlib.sha256(request.content).hexdigest(),
            )
            batch_id, kind, digest = request.url.path.rsplit("/", 3)[-3:]
            if start == 16 * 1024 * 1024 and not retried:
                retried = True
                return httpx.Response(500, request=request)
            response = {
                "batchId": batch_id,
                "kind": kind,
                "sha256": digest,
                "status": "linked" if end + 1 == total else "partial",
            }
            if end + 1 < total:
                response["nextOffset"] = end + 1
            return httpx.Response(202 if end + 1 < total else 200, json=response, request=request)

        with TemporaryDirectory() as temp:
            root = Path(temp)
            store = self._store(root)
            incoming = store.data_dir / "large.pdf"
            incoming.parent.mkdir(parents=True, exist_ok=True)
            with incoming.open("wb") as handle:
                handle.write(b"%PDF-1.7\n")
                handle.truncate(total)
            manifest = spool_file(
                incoming,
                kind="asset",
                content_type="application/pdf",
                source_url="https://example.edu/large.pdf",
            )
            item = PublicationObjectPlanItem(
                kind="asset",
                sha256=manifest.sha256,
                r2Key=f"publications/{manifest.sha256}",
                status="upload_required",
                uploadUrl=(
                    f"{self.server}/api/ingestion/publications/objects/batch/asset/{manifest.sha256}"
                ),
                requiredHeaders={"Content-Type": "application/pdf"},
            )
            http = httpx.Client(transport=httpx.MockTransport(handler))
            sync = IngestionSyncClient(
                store.database,
                store.data_dir,
                self.server,
                self.ingestion_secret,
                http_client=http,
            )
            try:
                sync._upload_object(
                    "batch", item, [BatchObject("item-key", manifest)], SyncOptions(max_retries=1)
                )
            finally:
                sync.close()
                store.close()

        ranges = [request.headers["content-range"] for request in upload_requests]
        self.assertEqual(
            ranges,
            [
                f"bytes 0-{16 * 1024 * 1024 - 1}/{total}",
                f"bytes {16 * 1024 * 1024}-{32 * 1024 * 1024 - 1}/{total}",
                f"bytes {16 * 1024 * 1024}-{32 * 1024 * 1024 - 1}/{total}",
                f"bytes {32 * 1024 * 1024}-{total - 1}/{total}",
            ],
        )

    def test_large_upload_retries_stream_without_retaining_request_bytes(self) -> None:
        checked: list[tuple[int, int, str]] = []

        class Reader(httpx.BaseTransport):
            def handle_request(self, request: httpx.Request) -> httpx.Response:
                sizes = []
                digest = hashlib.sha256()
                for block in request.stream:
                    sizes.append(len(block))
                    digest.update(block)
                checked.append((sum(sizes), max(sizes), digest.hexdigest()))
                return httpx.Response(503 if len(checked) == 1 else 200)

        payload = b"X" * (1024 * 1024 + 147)
        with TemporaryDirectory() as temp, httpx.Client(transport=Reader()) as http:
            client = IngestionSyncClient(
                None,
                Path(temp),
                self.server,
                self.ingestion_secret,
                http_client=http,
                sleep=lambda _: None,
            )
            response = client._api_request(
                "PUT", "/chunk", options=SyncOptions(max_retries=1), headers={}, content=payload
            )
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.request.headers["content-length"], str(len(payload)))
            self.assertNotIn("transfer-encoding", response.request.headers)
            with self.assertRaises(httpx.RequestNotRead):
                _ = response.request.content
        self.assertEqual(
            checked, [(len(payload), 64 * 1024, hashlib.sha256(payload).hexdigest())] * 2
        )

    def test_chunk_upload_cannot_finish_early_or_skip_a_range(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            path = root / "report.pdf"
            with path.open("wb") as output:
                output.truncate(32 * 1024 * 1024 + 1)
            manifest = spool_file(path, kind="asset", content_type="application/pdf")
            claim = {"batchId": "batch", "kind": "asset", "sha256": manifest.sha256}
            plan = PublicationObjectPlanItem(
                kind="asset",
                sha256=manifest.sha256,
                r2Key=f"publications/{manifest.sha256}",
                status="upload_required",
                uploadUrl=f"{self.server}/api/ingestion/publications/objects/batch/asset/{manifest.sha256}",
                requiredHeaders={"Content-Type": "application/pdf"},
            )
            for code, extra, expected in (
                (200, {"status": "linked"}, "premature_object_upload_ack"),
                (202, {"status": "linked"}, "object_upload_status_mismatch"),
                (
                    200,
                    {"status": "partial", "nextOffset": 16 * 1024 * 1024},
                    "object_upload_status_mismatch",
                ),
                (
                    202,
                    {"status": "partial", "nextOffset": 32 * 1024 * 1024},
                    "object_upload_offset_mismatch",
                ),
            ):

                def receipt(request: httpx.Request, body=extra, status=code) -> httpx.Response:
                    return httpx.Response(status, json={**claim, **body}, request=request)

                with (
                    self.subTest(code=code, extra=extra),
                    httpx.Client(transport=httpx.MockTransport(receipt)) as http,
                ):
                    client = IngestionSyncClient(
                        None, root, self.server, self.ingestion_secret, http_client=http
                    )
                    with self.assertRaisesRegex(SyncProtocolError, expected):
                        client._upload_object(
                            "batch", plan, [BatchObject("key", manifest)], SyncOptions()
                        )

    def test_legacy_large_video_cannot_send_bytes_but_existing_object_is_reused(self) -> None:
        def reject_put(request: httpx.Request) -> httpx.Response:
            self.fail("legacy video bytes must never reach the transport")

        with (
            TemporaryDirectory() as temp,
            httpx.Client(transport=httpx.MockTransport(reject_put)) as http,
        ):
            root = Path(temp)
            client = IngestionSyncClient(
                None, root, self.server, self.ingestion_secret, http_client=http
            )
            for kind, mime, head in (
                ("asset", "application/pdf", b"\0\0\0\x18ftypisom\0\0\0\0isomavc1"),
                ("media", "video/webm", b"\x1aE\xdf\xa3"),
            ):
                with self.subTest(kind=kind):
                    path = root / "retained"
                    with path.open("wb") as output:
                        output.write(head)
                        output.truncate(MAX_ARCHIVED_VIDEO_BYTES + 1)
                    manifest = spool_file(path, kind=kind, content_type=mime)
                    plan = PublicationObjectPlanItem(
                        kind=kind,
                        sha256=manifest.sha256,
                        r2Key=f"publications/{manifest.sha256}",
                        status="upload_required",
                        uploadUrl=f"{self.server}/api/ingestion/publications/objects/batch/{kind}/{manifest.sha256}",
                        requiredHeaders={"Content-Type": mime},
                    )
                    with self.assertRaisesRegex(SyncProtocolError, "large_video_source_only"):
                        client._upload_object(
                            "batch", plan, [BatchObject("key", manifest)], SyncOptions()
                        )
                    path.unlink()
                    client._upload_object(
                        "batch",
                        plan.model_copy(update={"status": "already_present", "upload_url": None}),
                        [BatchObject("key", manifest)],
                        SyncOptions(),
                    )

    def test_batch_response_digest_is_strict_sha256(self) -> None:
        with self.assertRaises(ValidationError):
            IngestionBatchResponse.model_validate(
                {
                    "batchId": "batch",
                    "clientRunId": "run",
                    "payloadDigest": "not-a-digest",
                    "results": [],
                }
            )

    def test_batch_digest_matches_server_after_trim_transform(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            self.assertEqual(request.url.path, "/api/ingestion/publications/batches")
            payload = json.loads(request.content)
            # Zod parses and trims the request before the server computes its
            # canonical payload digest.
            server_payload = IngestionBatch.model_validate(payload)
            item = payload["items"][0]
            return httpx.Response(
                200,
                json={
                    "batchId": payload["batchId"],
                    "clientRunId": payload["clientRunId"],
                    "payloadDigest": hashlib.sha256(server_payload.payload_bytes()).hexdigest(),
                    "results": [
                        {
                            "sourceId": item["sourceId"],
                            "canonicalUrl": item["canonicalUrl"],
                            "revisionHash": item["revisionHash"],
                            "status": "created",
                            "publicationId": "publication-id",
                            "revisionId": "revision-id",
                        }
                    ],
                },
                request=request,
            )

        with TemporaryDirectory() as temp:
            root = Path(temp)
            store = self._store(root)
            client = httpx.Client(transport=httpx.MockTransport(handler))
            sync = IngestionSyncClient(
                store.database,
                store.data_dir,
                self.server,
                self.ingestion_secret,
                http_client=client,
            )
            try:
                article = self._article(1)
                article.title = "T" * 999 + " " + "overflow"
                publication = build_publication(
                    article,
                    publication_type="notice",
                    observed_at="2026-08-20",
                )
                batch = build_ingestion_batch(
                    [publication],
                    sources=[
                        PublicationSourceDescriptor(
                            id="source",
                            name=" Test source ",
                            allowedHosts=[" example.edu "],
                        )
                    ],
                    client_run_id=" run ",
                    batch_id=" batch ",
                    observed_at="2026-08-20",
                    producer_version=" crawler ",
                )
                response = sync._post_batch(batch, SyncOptions())
                self.assertEqual(response.payload_digest, batch.payload_sha256())
            finally:
                sync.close()
                store.close()

    @staticmethod
    def _source() -> SourceConfig:
        return SourceConfig(
            id="source",
            name="Test source",
            organization_level="department",
            seed_urls=["https://example.edu/"],
            allowed_hosts=["example.edu"],
        )

    @staticmethod
    def _discovery_source() -> SourceConfig:
        return SourceConfig(
            id="discovery",
            name="Discovery source",
            organization_level="department",
            seed_urls=["https://discovery.example.edu/"],
            allowed_hosts=["discovery.example.edu"],
            discovery_only=True,
        )

    @staticmethod
    def _article(number: int, *, rejected: bool = False) -> ArticleDocument:
        url = f"https://example.edu/news/{number}"
        if rejected:
            url += "-rejected"
        return ArticleDocument(
            url=url,
            source_id="source",
            title=f"Notice {number}",
            author="",
            published_at="2026-08-20",
            updated_at="2026-08-20T09:30:00",
            category="通知公告",
            summary="Summary",
            body_html=f"<p>HTML {number}</p>",
            body_text=f"Text {number}",
            body_markdown=f"Markdown {number}",
            extraction_method="article",
            source_page_url=url,
        )

    def _store(self, root: Path) -> Store:
        store = Store(root / "crawler.sqlite", root / "data")
        store.add_source(self._source())
        return store

    def test_default_http_timeout_covers_long_ingestion_transactions(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            store = self._store(root)
            sync = IngestionSyncClient(
                store.database,
                store.data_dir,
                self.server,
                self.ingestion_secret,
            )
            try:
                self.assertEqual(sync.http.timeout.read, DEFAULT_HTTP_TIMEOUT)
                self.assertEqual(sync.http.timeout.write, DEFAULT_HTTP_TIMEOUT)
            finally:
                sync.close()
                store.close()

    def test_server_configuration_must_be_an_origin(self) -> None:
        invalid_servers = [
            "https://user@example.test",
            "https://example.test/api",
            "https://example.test?query=value",
            "https://example.test#fragment",
        ]
        with TemporaryDirectory() as temp:
            root = Path(temp)
            store = self._store(root)
            try:
                for server in invalid_servers:
                    with (
                        self.subTest(server=server),
                        self.assertRaisesRegex(ValueError, "must be an HTTP\\(S\\) origin"),
                    ):
                        IngestionSyncClient(
                            store.database,
                            store.data_dir,
                            server,
                            self.ingestion_secret,
                        )
            finally:
                store.close()

    @staticmethod
    def _batch_response(request: httpx.Request, *, statuses: dict[str, str] | None = None) -> dict:
        payload = json.loads(request.content)
        results = []
        for item in payload["items"]:
            results.append(
                {
                    "sourceId": item["sourceId"],
                    "canonicalUrl": item["canonicalUrl"],
                    "revisionHash": item["revisionHash"],
                    "status": (statuses or {}).get(item["canonicalUrl"], "created"),
                    "publicationId": "publication-id",
                    "revisionId": "revision-id",
                    **(
                        {"error": "unsafe server detail containing secret-token"}
                        if (statuses or {}).get(item["canonicalUrl"]) == "rejected"
                        else {}
                    ),
                }
            )
        return {
            "batchId": payload["batchId"],
            "clientRunId": payload["clientRunId"],
            "payloadDigest": hashlib.sha256(request.content).hexdigest(),
            "results": results,
        }

    def _plan_response(self, request: httpx.Request, *, upload: bool) -> dict:
        payload = json.loads(request.content)
        objects = []
        for item in payload["objects"]:
            objects.append(
                {
                    "kind": item["kind"],
                    "sha256": item["sha256"],
                    "r2Key": f"publications/{item['sha256']}",
                    "status": "upload_required" if upload else "already_present",
                    "uploadUrl": (
                        f"{self.server}/api/ingestion/publications/objects/"
                        f"{payload['batchId']}/{item['kind']}/{item['sha256']}"
                        if upload
                        else None
                    ),
                    "requiredHeaders": {
                        "Content-Type": "text/html"
                        if item["kind"] == "body_html"
                        else "text/markdown",
                    },
                }
            )
        return {"batchId": payload["batchId"], "objects": objects}

    @staticmethod
    def _upload_response(request: httpx.Request) -> dict:
        batch_id, kind, sha256 = request.url.path.rsplit("/", 3)[-3:]
        return {
            "batchId": batch_id,
            "kind": kind,
            "sha256": sha256,
            "status": "linked",
        }

    def test_sync_uploads_plan_objects_with_exact_headers_and_no_secrets(self) -> None:
        batch_requests: list[httpx.Request] = []
        plan_requests: list[dict] = []
        upload_requests: list[httpx.Request] = []
        ingestion_secret = "machine-ingestion-secret"

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/ingestion/publications/batches":
                batch_requests.append(request)
                return httpx.Response(
                    200,
                    json=self._batch_response(request),
                    request=request,
                )
            if request.url.path == "/api/ingestion/publications/objects/plan":
                self.assertEqual(request.headers[INGESTION_SECRET_HEADER], ingestion_secret)
                plan_requests.append(json.loads(request.content))
                return httpx.Response(
                    200, json=self._plan_response(request, upload=True), request=request
                )
            if request.url.path.startswith("/api/ingestion/publications/objects/"):
                upload_requests.append(request)
                self.assertEqual(request.headers[INGESTION_SECRET_HEADER], ingestion_secret)
                return httpx.Response(
                    200,
                    json=self._upload_response(request),
                    request=request,
                )
            raise AssertionError(f"unexpected sync request: {request.url}")

        with TemporaryDirectory() as temp:
            root = Path(temp)
            store = self._store(root)
            client = httpx.Client(transport=httpx.MockTransport(handler))
            try:
                store.enqueue_article_for_sync(self._article(1))
                sync = IngestionSyncClient(
                    store.database,
                    store.data_dir,
                    self.server,
                    ingestion_secret,
                    http_client=client,
                )
                summary = sync.sync()
                self.assertEqual(summary["acked"], 1)
                self.assertEqual(summary["failed"], 0)
                self.assertEqual(len(batch_requests), 1)
                batch_payload = json.loads(batch_requests[0].content)
                self.assertEqual(
                    batch_requests[0].headers["Idempotency-Key"],
                    batch_payload["batchId"],
                )
                self.assertEqual(
                    batch_requests[0].headers[INGESTION_SECRET_HEADER],
                    ingestion_secret,
                )
                self.assertEqual(len(plan_requests), 1)
                self.assertEqual(len(upload_requests), len(plan_requests[0]["objects"]))
                for request in upload_requests:
                    self.assertNotIn("authorization", request.headers)
                    self.assertEqual(
                        request.headers[INGESTION_SECRET_HEADER],
                        ingestion_secret,
                    )
                    self.assertIn(
                        request.headers["content-type"],
                        {"text/html", "text/markdown"},
                    )
                with store.database.session_factory() as session:
                    batch = session.scalar(select(SyncBatch))
                    outbox = session.scalars(select(SyncOutbox)).all()
                    self.assertEqual(batch.status, "acked")
                    self.assertTrue(all(row.status == "acked" for row in outbox))
                    self.assertTrue(batch.response_json)
                    self.assertTrue(
                        all(
                            row.batch_id == batch.id and row.response_json is None for row in outbox
                        )
                    )
                    durable = " ".join(
                        [
                            batch.response_json or "",
                            *(row.payload_json for row in outbox),
                            *(row.object_manifest_json for row in outbox),
                        ]
                    )
                    self.assertNotIn(ingestion_secret, durable)
                    self.assertNotIn("uploadUrl", durable)
            finally:
                sync.close()
                store.close()

    def test_sync_never_sends_secret_to_an_unexpected_upload_url(self) -> None:
        requested_urls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requested_urls.append(str(request.url))
            if request.url.path == "/api/ingestion/publications/batches":
                return httpx.Response(200, json=self._batch_response(request), request=request)
            if request.url.path == "/api/ingestion/publications/objects/plan":
                response = self._plan_response(request, upload=True)
                response["objects"][0]["uploadUrl"] = "https://attacker.example/upload"
                return httpx.Response(200, json=response, request=request)
            raise AssertionError(f"unexpected request: {request.url}")

        with TemporaryDirectory() as temp:
            root = Path(temp)
            store = self._store(root)
            client = httpx.Client(transport=httpx.MockTransport(handler))
            try:
                store.enqueue_article_for_sync(self._article(20))
                sync = IngestionSyncClient(
                    store.database,
                    store.data_dir,
                    self.server,
                    self.ingestion_secret,
                    http_client=client,
                )
                summary = sync.sync()
                self.assertEqual(summary["failed"], 1)
                self.assertFalse(
                    any(url.startswith("https://attacker.example") for url in requested_urls)
                )
                with store.database.session_factory() as session:
                    batch = session.scalar(select(SyncBatch))
                    self.assertEqual(batch.last_error, "object_upload_url_mismatch")
            finally:
                sync.close()
                store.close()

    def test_sync_does_not_complete_objects_linked_during_planning(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/ingestion/publications/batches":
                return httpx.Response(200, json=self._batch_response(request), request=request)
            if request.url.path == "/api/ingestion/publications/objects/plan":
                return httpx.Response(
                    200,
                    json=self._plan_response(request, upload=False),
                    request=request,
                )
            raise AssertionError(f"unexpected sync request: {request.url}")

        with TemporaryDirectory() as temp:
            root = Path(temp)
            store = self._store(root)
            client = httpx.Client(transport=httpx.MockTransport(handler))
            try:
                store.enqueue_article_for_sync(self._article(2))
                sync = IngestionSyncClient(
                    store.database,
                    store.data_dir,
                    self.server,
                    self.ingestion_secret,
                    http_client=client,
                )

                summary = sync.sync()

                self.assertEqual(summary["acked"], 1)
                self.assertEqual(summary["failed"], 0)
            finally:
                sync.close()
                store.close()

    def test_shared_media_deduplicates_plan_when_link_metadata_and_mime_differ(
        self,
    ) -> None:
        plan_requests: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/ingestion/publications/batches":
                return httpx.Response(200, json=self._batch_response(request), request=request)
            if request.url.path == "/api/ingestion/publications/objects/plan":
                plan_requests.append(json.loads(request.content))
                return httpx.Response(
                    200,
                    json=self._plan_response(request, upload=True),
                    request=request,
                )
            if request.url.path.startswith("/api/ingestion/publications/objects/"):
                return httpx.Response(
                    200,
                    json=self._upload_response(request),
                    request=request,
                )
            raise AssertionError(f"unexpected sync request: {request.url}")

        with TemporaryDirectory() as temp:
            root = Path(temp)
            store = self._store(root)
            client = httpx.Client(transport=httpx.MockTransport(handler))
            try:
                outbox = IngestionOutbox(store.database)
                source = store.source_descriptor("source")
                first_manifest = spool_bytes(
                    root / "data",
                    b"shared media bytes",
                    kind="media",
                    content_type="image/png",
                    sort_order=0,
                    alt_text="first article",
                )
                second_manifest = spool_bytes(
                    root / "data",
                    b"shared media bytes",
                    kind="media",
                    content_type="image/jpeg",
                    sort_order=1,
                    alt_text="second article",
                )
                outbox.enqueue_publication(
                    build_publication(
                        self._article(1),
                        objects=[wire_manifest(first_manifest)],
                    ),
                    source=source,
                    local_objects=[first_manifest],
                )
                outbox.enqueue_publication(
                    build_publication(
                        self._article(2),
                        objects=[wire_manifest(second_manifest)],
                    ),
                    source=source,
                    local_objects=[second_manifest],
                )
                sync = IngestionSyncClient(
                    store.database,
                    store.data_dir,
                    self.server,
                    self.ingestion_secret,
                    http_client=client,
                )
                summary = sync.sync(options=SyncOptions(batch_size=2))
                self.assertEqual(summary["acked"], 1)
                self.assertEqual(summary["failed"], 0)
                self.assertEqual(len(plan_requests), 1)
                media_objects = [
                    item for item in plan_requests[0]["objects"] if item["kind"] == "media"
                ]
                self.assertEqual(len(media_objects), 1)
            finally:
                sync.close()
                store.close()

    def test_mixed_result_only_plans_accepted_objects_and_marks_partial(self) -> None:
        plan_requests: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/ingestion/publications/batches":
                payload = json.loads(request.content)
                statuses = {item["canonicalUrl"]: "created" for item in payload["items"]}
                rejected_url = next(url for url in statuses if url.endswith("-rejected"))
                statuses[rejected_url] = "rejected"
                return httpx.Response(
                    200,
                    json=self._batch_response(request, statuses=statuses),
                    request=request,
                )
            if request.url.path == "/api/ingestion/publications/objects/plan":
                plan_requests.append(json.loads(request.content))
                return httpx.Response(
                    200, json=self._plan_response(request, upload=False), request=request
                )
            raise AssertionError(f"rejected item should not cause object request: {request.url}")

        with TemporaryDirectory() as temp:
            root = Path(temp)
            store = self._store(root)
            client = httpx.Client(transport=httpx.MockTransport(handler))
            try:
                store.enqueue_article_for_sync(self._article(1))
                store.enqueue_article_for_sync(self._article(2, rejected=True))
                sync = IngestionSyncClient(
                    store.database,
                    store.data_dir,
                    self.server,
                    self.ingestion_secret,
                    http_client=client,
                )
                summary = sync.sync()
                self.assertEqual(summary["failed"], 1)
                self.assertEqual(summary["rejected"], 1)
                self.assertEqual(len(plan_requests), 1)
                with store.database.session_factory() as session:
                    batch = session.scalar(select(SyncBatch))
                    items = session.scalars(
                        select(SyncBatchItem).order_by(SyncBatchItem.canonical_url)
                    ).all()
                    rows = {
                        row.entity_key: row for row in session.scalars(select(SyncOutbox)).all()
                    }
                    self.assertEqual(batch.status, "partial")
                    self.assertEqual(batch.last_error, "server_rejected")
                    self.assertEqual(
                        {item.status for item in items},
                        {"acked", "rejected"},
                    )
                    self.assertEqual(
                        {row.status for row in rows.values()},
                        {"acked", "failed"},
                    )
                    self.assertEqual(len(json.loads(batch.response_json)["results"]), 2)
                    self.assertTrue(
                        all(
                            row.batch_id == batch.id and row.response_json is None
                            for row in rows.values()
                        )
                    )
                    self.assertNotIn("unsafe server detail", batch.response_json or "")
                    self.assertNotIn("secret-token", batch.response_json or "")
            finally:
                sync.close()
                store.close()

    def test_unchanged_items_skip_object_requests_and_ack(self) -> None:
        # The server only registers batch object claims when it creates or
        # updates a revision; items reported as "unchanged" have no claims,
        # so planning their objects would fail with http_404. Their bytes
        # were delivered with the batch that first created the revision.
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/ingestion/publications/batches":
                payload = json.loads(request.content)
                statuses = {item["canonicalUrl"]: "unchanged" for item in payload["items"]}
                return httpx.Response(
                    200,
                    json=self._batch_response(request, statuses=statuses),
                    request=request,
                )
            raise AssertionError(f"unchanged item must not cause object request: {request.url}")

        with TemporaryDirectory() as temp:
            root = Path(temp)
            store = self._store(root)
            client = httpx.Client(transport=httpx.MockTransport(handler))
            try:
                store.enqueue_article_for_sync(self._article(1))
                store.enqueue_article_for_sync(self._article(2))
                sync = IngestionSyncClient(
                    store.database,
                    store.data_dir,
                    self.server,
                    self.ingestion_secret,
                    http_client=client,
                )
                summary = sync.sync()
                self.assertEqual(summary["acked"], 1)
                self.assertEqual(summary["failed"], 0)
                with store.database.session_factory() as session:
                    batch = session.scalar(select(SyncBatch))
                    self.assertEqual(batch.status, "acked")
                    self.assertEqual(batch.last_error, None)
                    rows = session.scalars(select(SyncOutbox)).all()
                    self.assertEqual({row.status for row in rows}, {"acked"})
            finally:
                sync.close()
                store.close()

    def test_batch_image_conflict_replays_only_unaffected_immutable_items(self) -> None:
        image = "https://example.edu/images/shared.png"
        image_key = hashlib.sha256(image.encode()).hexdigest()
        posted: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/batches"):
                wire = json.loads(request.content)
                posted.append(wire)
                self.assertEqual(request.headers["Idempotency-Key"], wire["batchId"])
                if len(posted) == 1:
                    return httpx.Response(
                        400,
                        json={
                            "error": f"Image source {image_key} does not match its stored URL",
                        },
                    )
                return httpx.Response(200, json=self._batch_response(request))
            self.assertTrue(request.url.path.endswith("/objects/plan"))
            return httpx.Response(200, json=self._plan_response(request, upload=False))

        with (
            TemporaryDirectory() as temp,
            closing(self._store(Path(temp))) as store,
            httpx.Client(transport=httpx.MockTransport(handler)) as http,
        ):
            for number in range(4):
                article = self._article(number)
                if number % 2:
                    article.images = [ImageRef(url=image)]
                store.enqueue_article_for_sync(article)
            with store.database.session_factory() as session:
                original_events = {
                    row.event_id: (row.payload_json, row.payload_sha256, row.object_manifest_json)
                    for row in session.scalars(select(SyncOutbox))
                }
            sync = IngestionSyncClient(
                store.database,
                store.data_dir,
                self.server,
                self.ingestion_secret,
                http_client=http,
            )
            result = sync.sync(
                run_id="original-run",
                options=SyncOptions(
                    missing_only=True,
                    producer_version="original-producer",
                    additional_sources=(
                        PublicationSourceDescriptor(
                            id="extra",
                            name="Extra snapshot",
                            allowedHosts=["extra.example.edu"],
                        ),
                    ),
                ),
            )
            self.assertEqual((result["failed"], result["rejected"], len(posted)), (1, 2, 1))
            with store.database.session_factory() as session:
                before = session.get(SyncBatch, posted[0]["batchId"])
                child_id = json.loads(before.response_json)["retryBatchId"]
                child = session.get(SyncBatch, child_id)
                self.assertEqual(
                    (before.status, before.last_error, before.attempts),
                    (
                        "failed",
                        "image_source_conflict",
                        1,
                    ),
                )
                self.assertEqual(
                    before.payload_sha256, IngestionBatch.model_validate(posted[0]).payload_sha256()
                )
                self.assertEqual((child.status, child.attempts), ("pending", 0))
                self.assertEqual(child.sources_json, before.sources_json)
                self.assertEqual(child.run_id, before.run_id)
                items = session.scalars(
                    select(SyncBatchItem).where(SyncBatchItem.batch_id == before.id)
                ).all()
                self.assertEqual(len(items), 4)
                for item in items:
                    event_row = session.get(SyncOutbox, item.item_key)
                    if item.canonical_url.endswith(("/1", "/3")):
                        self.assertEqual(
                            (item.status, event_row.status, event_row.batch_id),
                            (
                                "failed",
                                "failed",
                                before.id,
                            ),
                        )
                    else:
                        self.assertEqual(
                            (item.status, event_row.status, event_row.batch_id),
                            (
                                "superseded",
                                "batched",
                                child_id,
                            ),
                        )
                rows = {
                    row.event_id: (row.payload_json, row.payload_sha256, row.object_manifest_json)
                    for row in session.scalars(select(SyncOutbox))
                }
                self.assertEqual(rows, original_events)
            # A fresh client has no in-memory partition or prior options.
            sync = IngestionSyncClient(
                store.database,
                store.data_dir,
                self.server,
                self.ingestion_secret,
                http_client=http,
            )
            second = sync.sync(run_id="later-run", options=SyncOptions(batch_size=1))
            self.assertEqual((second["replayed"], second["created"], second["acked"]), (1, 0, 1))
            expected = {
                **posted[0],
                "batchId": child_id,
                "items": [
                    item for item in posted[0]["items"] if image_key not in item["imageSources"]
                ],
            }
            self.assertEqual(posted, [posted[0], expected])
            self.assertEqual(expected["revisionPolicy"], "missingOnly")
            self.assertEqual(sync.sync()["batches"], 0)

    def test_image_conflict_does_not_split_unknown_complete_or_non_batch_failures(self) -> None:
        image = "https://example.edu/images/shared.png"
        image_key = hashlib.sha256(image.encode()).hexdigest()
        stored = f"Image source {image_key} does not match its stored URL"
        for declarations, status, reply, upload in (
            ((False, False), 400, {"error": stored}, False),
            ((True,), 400, {"error": stored}, False),
            ((True, True), 400, {"error": stored}, False),
            ((True, False), 409, {"error": stored}, False),
            (
                (True, False),
                400,
                {"error": f"Image source key does not match its URL: {image_key}"},
                False,
            ),
            ((True, False), 400, {"error": stored, "extra": self.ingestion_secret}, False),
            ((True, False), 400, {"error": stored}, True),
        ):
            with (
                self.subTest(declarations=declarations, status=status, reply=reply, upload=upload),
                TemporaryDirectory() as temp,
                closing(self._store(Path(temp))) as store,
            ):

                def handler(request: httpx.Request) -> httpx.Response:
                    if request.url.path.endswith("/batches"):
                        if upload:
                            return httpx.Response(200, json=self._batch_response(request))
                        return httpx.Response(status, json=reply)
                    self.assertTrue(upload)
                    if request.url.path.endswith("/objects/plan"):
                        return httpx.Response(200, json=self._plan_response(request, upload=True))
                    self.assertEqual(request.method, "PUT")
                    return httpx.Response(status, json=reply)

                for number, has_image in enumerate(declarations):
                    article = self._article(number)
                    if has_image:
                        article.images = [ImageRef(url=image)]
                    store.enqueue_article_for_sync(article)
                with httpx.Client(transport=httpx.MockTransport(handler)) as http:
                    sync = IngestionSyncClient(
                        store.database,
                        store.data_dir,
                        self.server,
                        self.ingestion_secret,
                        http_client=http,
                    )
                    result = sync.sync()
                self.assertEqual((result["failed"], result["rejected"]), (1, 0))
                with store.database.session_factory() as session:
                    (only,) = session.scalars(select(SyncBatch)).all()
                    self.assertEqual((only.status, only.last_error), ("failed", f"http_{status}"))
                    self.assertNotIn(self.ingestion_secret, only.response_json)
                    for row in session.scalars(select(SyncOutbox)):
                        self.assertEqual((row.status, row.batch_id), ("failed", only.id))

    def test_image_conflict_rolls_back_a_split_that_fails_after_flush(self) -> None:
        image = "https://example.edu/images/shared.png"
        with TemporaryDirectory() as temp, closing(self._store(Path(temp))) as store:
            bad = self._article(1)
            bad.images = [ImageRef(url=image)]
            store.enqueue_article_for_sync(bad)
            store.enqueue_article_for_sync(self._article(2))
            outbox = IngestionOutbox(store.database)
            original = outbox.build_batch(
                run_id="original-run",
                batch_id="original-batch",
                producer_version="crawler",
                observed_at="2026-08-20",
            )
            outbox.mark_batch(original.batch_id, status="uploading")

            def fail_child_commit(session, _context):
                if any(
                    isinstance(row, SyncBatch) and row.id != original.batch_id
                    for row in session.new
                ):
                    raise RuntimeError("simulated child insert failure")

            with self.assertRaisesRegex(RuntimeError, "simulated child insert failure"):
                event.listen(store.database.session_factory, "after_flush", fail_child_commit)
                try:
                    outbox.isolate_image_source_conflict(
                        original, hashlib.sha256(image.encode()).hexdigest()
                    )
                finally:
                    event.remove(store.database.session_factory, "after_flush", fail_child_commit)

            with store.database.session_factory() as session:
                (existing,) = session.scalars(select(SyncBatch)).all()
                self.assertEqual((existing.id, existing.status), (original.batch_id, "uploading"))
                self.assertIsNone(existing.response_json)
                for row in session.scalars(select(SyncOutbox)):
                    self.assertEqual((row.status, row.batch_id), ("uploading", original.batch_id))
                for item in session.scalars(select(SyncBatchItem)):
                    self.assertEqual((item.status, item.batch_id), ("uploading", original.batch_id))

    def test_large_batch_checks_existing_objects_at_protocol_limit(self) -> None:
        plan_requests: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/ingestion/publications/batches":
                return httpx.Response(200, json=self._batch_response(request), request=request)
            if request.url.path == "/api/ingestion/publications/objects/plan":
                payload = json.loads(request.content)
                plan_requests.append(payload)
                return httpx.Response(
                    200,
                    json=self._plan_response(request, upload=False),
                    request=request,
                )
            raise AssertionError(f"unexpected sync request: {request.url}")

        with TemporaryDirectory() as temp:
            root = Path(temp)
            store = self._store(root)
            client = httpx.Client(transport=httpx.MockTransport(handler))
            sync = IngestionSyncClient(
                store.database,
                store.data_dir,
                self.server,
                self.ingestion_secret,
                http_client=client,
            )
            try:
                outbox = IngestionOutbox(store.database)
                source = store.source_descriptor("source")
                for number in range(100):
                    # One publication spans two object plans. The batch
                    # still exercises the 100-article boundary.
                    local_objects = tuple(
                        spool_bytes(
                            root / "data",
                            f"{number}-{index}".encode(),
                            kind="asset",
                            content_type="application/octet-stream",
                        )
                        for index in range(148 if number == 0 else 6)
                    )
                    outbox.enqueue_publication(
                        build_publication(
                            self._article(number),
                            objects=[wire_manifest(item) for item in local_objects],
                        ),
                        source=source,
                        local_objects=local_objects,
                    )
                summary = sync.sync(options=SyncOptions(batch_size=100))
                self.assertEqual(summary["acked"], 1)
                self.assertEqual(summary["failed"], 0)
                plan_sizes = [len(request["objects"]) for request in plan_requests]
                self.assertEqual(plan_sizes, [MAX_OBJECT_PLAN_OBJECTS] * 7 + [42])
                object_keys = [
                    (item["kind"], item["sha256"])
                    for request in plan_requests
                    for item in request["objects"]
                ]
                self.assertEqual(object_keys, sorted(object_keys))
                self.assertEqual(len(object_keys), len(set(object_keys)))
            finally:
                sync.close()
                store.close()

    def test_stable_worker_upload_plan_is_reused_across_windows(self) -> None:
        requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            if request.url.path == "/api/ingestion/publications/batches":
                return httpx.Response(200, json=self._batch_response(request), request=request)
            if request.url.path == "/api/ingestion/publications/objects/plan":
                return httpx.Response(
                    200, json=self._plan_response(request, upload=True), request=request
                )
            return httpx.Response(200, json=self._upload_response(request), request=request)

        with TemporaryDirectory() as temp:
            store = self._store(Path(temp))
            client = httpx.Client(transport=httpx.MockTransport(handler))
            sync = IngestionSyncClient(
                store.database,
                store.data_dir,
                self.server,
                self.ingestion_secret,
                http_client=client,
            )
            try:
                store.enqueue_article_for_sync(self._article(1))
                store.enqueue_article_for_sync(self._article(2))
                summary = sync.sync(options=SyncOptions(object_concurrency=2))
                self.assertEqual(summary["acked"], 1)
                self.assertEqual(summary["failed"], 0)
                self.assertEqual(sum(r.url.path.endswith("/plan") for r in requests), 1)
                self.assertEqual(sum(r.method == "PUT" for r in requests), 4)
            finally:
                sync.close()
                client.close()
                store.close()

    def test_sync_rejects_batch_size_above_protocol_limit(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            store = self._store(root)
            try:
                sync = IngestionSyncClient(
                    store.database,
                    store.data_dir,
                    self.server,
                    self.ingestion_secret,
                )
                with self.assertRaisesRegex(ValueError, "between 1 and 100"):
                    sync.sync(options=SyncOptions(batch_size=101))
            finally:
                sync.close()
                store.close()

    def test_sync_rejects_unsafe_concurrency_values(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            store = self._store(root)
            try:
                sync = IngestionSyncClient(
                    store.database,
                    store.data_dir,
                    self.server,
                    self.ingestion_secret,
                )
                with self.assertRaisesRegex(
                    ValueError,
                    f"batch concurrency must be between 1 and {MAX_BATCH_CONCURRENCY}",
                ):
                    sync.sync(options=SyncOptions(batch_concurrency=MAX_BATCH_CONCURRENCY + 1))
                with self.assertRaisesRegex(
                    ValueError,
                    f"object concurrency must be between 1 and {MAX_OBJECT_CONCURRENCY}",
                ):
                    sync.sync(options=SyncOptions(object_concurrency=MAX_OBJECT_CONCURRENCY + 1))
            finally:
                sync.close()
                store.close()

    def test_batch_delivery_is_concurrent_but_claims_are_serial_and_bounded(self) -> None:
        lock = threading.Lock()
        entered = threading.Barrier(3, timeout=5)
        active = 0
        max_active = 0
        deliveries = 0

        with TemporaryDirectory() as temp:
            root = Path(temp)
            store = self._store(root)
            try:
                for number in range(5):
                    store.enqueue_article_for_sync(self._article(number))
                sync = IngestionSyncClient(
                    store.database,
                    store.data_dir,
                    self.server,
                    self.ingestion_secret,
                )

                def deliver(batch, _options, _object_executor):
                    nonlocal active, max_active, deliveries
                    with lock:
                        deliveries += 1
                        call_number = deliveries
                        active += 1
                        max_active = max(max_active, active)
                    try:
                        if call_number <= 3:
                            entered.wait()
                        self.assertEqual(
                            sync.outbox.mark_batch(batch.batch_id, status="acked"),
                            None,
                        )
                        return DeliveryResult("acked", len(batch.items), 0)
                    finally:
                        with lock:
                            active -= 1

                sync._deliver = deliver
                summary = sync.sync(
                    options=SyncOptions(batch_size=1, batch_concurrency=3),
                )
                self.assertEqual(
                    {
                        key: summary[key]
                        for key in (
                            "batches",
                            "replayed",
                            "created",
                            "acked",
                            "failed",
                            "rejected",
                            "pending",
                            "items",
                            "status",
                        )
                    },
                    {
                        "batches": 5,
                        "replayed": 0,
                        "created": 5,
                        "acked": 5,
                        "failed": 0,
                        "rejected": 0,
                        "pending": 0,
                        "items": 5,
                        "status": "completed",
                    },
                )
                self.assertEqual(max_active, 3)
                with store.database.session_factory() as session:
                    batches = session.scalars(select(SyncBatch)).all()
                    items = session.scalars(select(SyncBatchItem)).all()
                    rows = session.scalars(select(SyncOutbox)).all()
                    self.assertEqual(len(batches), 5)
                    self.assertEqual(len(items), 5)
                    self.assertEqual(len({item.item_key for item in items}), 5)
                    self.assertEqual({row.status for row in rows}, {"acked"})
            finally:
                sync.close()
                store.close()

    def test_batch_concurrency_honors_exact_max_batches_and_summary(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            store = self._store(root)
            try:
                for number in range(5):
                    store.enqueue_article_for_sync(self._article(number))
                sync = IngestionSyncClient(
                    store.database,
                    store.data_dir,
                    self.server,
                    self.ingestion_secret,
                )

                def deliver(batch, _options, _object_executor):
                    sync.outbox.mark_batch(batch.batch_id, status="acked")
                    return DeliveryResult("acked", len(batch.items), 0)

                sync._deliver = deliver
                summary = sync.sync(
                    options=SyncOptions(batch_size=1, batch_concurrency=4, max_batches=2),
                )
                self.assertEqual(summary["batches"], 2)
                self.assertEqual(summary["created"], 2)
                self.assertEqual(summary["items"], 2)
                self.assertEqual(summary["acked"], 2)
                self.assertEqual(summary["failed"], 0)
                self.assertEqual(summary["pending"], 0)
                self.assertEqual(summary["status"], "completed")
                with store.database.session_factory() as session:
                    self.assertEqual(session.scalar(select(func.count()).select_from(SyncBatch)), 2)
                    rows = session.scalars(select(SyncOutbox)).all()
                    self.assertEqual(
                        {row.status for row in rows},
                        {"acked", "pending"},
                    )
                    self.assertEqual(sum(row.status == "acked" for row in rows), 2)
            finally:
                sync.close()
                store.close()

    def test_batch_failure_drains_other_workers_and_is_recoverable(self) -> None:
        lock = threading.Lock()
        failed = False
        failed_batch_id = ""

        with TemporaryDirectory() as temp:
            root = Path(temp)
            store = self._store(root)
            try:
                for number in range(4):
                    store.enqueue_article_for_sync(self._article(number))
                sync = IngestionSyncClient(
                    store.database,
                    store.data_dir,
                    self.server,
                    self.ingestion_secret,
                )

                def fail_once(batch, _options, _object_executor):
                    nonlocal failed, failed_batch_id
                    with lock:
                        should_fail = not failed
                        if should_fail:
                            failed = True
                            failed_batch_id = batch.batch_id
                    if should_fail:
                        sync.outbox.mark_batch(batch.batch_id, status="uploading")
                        sync.outbox.mark_batch_error(batch.batch_id, "network_error")
                        raise SyncTransientError("network_error")
                    sync.outbox.mark_batch(batch.batch_id, status="acked")
                    return DeliveryResult("acked", len(batch.items), 0)

                sync._deliver = fail_once
                summary = sync.sync(
                    options=SyncOptions(batch_size=1, batch_concurrency=3),
                )
                self.assertEqual(summary["batches"], 3)
                self.assertEqual(summary["created"], 3)
                self.assertEqual(summary["acked"], 2)
                self.assertEqual(summary["pending"], 1)
                self.assertEqual(summary["failed"], 0)
                self.assertEqual(summary["status"], "partial")
                with store.database.session_factory() as session:
                    rows = session.scalars(select(SyncOutbox)).all()
                    self.assertEqual(
                        {row.status for row in rows}, {"uploading", "acked", "pending"}
                    )
                    replay = session.get(SyncBatch, failed_batch_id)
                    self.assertIsNotNone(replay)
                    self.assertEqual(replay.status, "uploading")

                seen: list[str] = []

                def retry(batch, _options, _object_executor):
                    seen.append("replay" if batch.batch_id == failed_batch_id else "new")
                    sync.outbox.mark_batch(batch.batch_id, status="acked")
                    return DeliveryResult("acked", len(batch.items), 0)

                sync._deliver = retry
                resumed = sync.sync(
                    options=SyncOptions(batch_size=1, batch_concurrency=2),
                )
                self.assertEqual(seen, ["replay", "new"])
                self.assertEqual(resumed["batches"], 2)
                self.assertEqual(resumed["replayed"], 1)
                self.assertEqual(resumed["created"], 1)
                self.assertEqual(resumed["acked"], 2)
                self.assertEqual(resumed["status"], "completed")
                with store.database.session_factory() as session:
                    self.assertEqual(
                        {row.status for row in session.scalars(select(SyncOutbox)).all()},
                        {"acked"},
                    )
            finally:
                sync.close()
                store.close()

    def test_object_plan_rejects_membership_outside_current_chunk(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/ingestion/publications/batches":
                return httpx.Response(200, json=self._batch_response(request), request=request)
            if request.url.path == "/api/ingestion/publications/objects/plan":
                payload = self._plan_response(request, upload=False)
                payload["objects"][0]["sha256"] = "f" * 64
                return httpx.Response(200, json=payload, request=request)
            raise AssertionError(f"membership failure should stop object delivery: {request.url}")

        with TemporaryDirectory() as temp:
            root = Path(temp)
            store = self._store(root)
            client = httpx.Client(transport=httpx.MockTransport(handler))
            try:
                store.enqueue_article_for_sync(self._article(13))
                sync = IngestionSyncClient(
                    store.database,
                    store.data_dir,
                    self.server,
                    self.ingestion_secret,
                    http_client=client,
                )
                summary = sync.sync()
                self.assertEqual(summary["failed"], 1)
                with store.database.session_factory() as session:
                    batch = session.scalar(select(SyncBatch))
                    self.assertEqual(batch.last_error, "object_plan_membership_mismatch")
            finally:
                sync.close()
                store.close()

    def test_object_reads_and_uploads_share_a_global_concurrency_limit(self) -> None:
        lock = threading.Lock()
        slots_full = threading.Event()
        release = threading.Event()
        plans_ready = threading.Barrier(3, timeout=5)
        active = 0
        max_active = 0
        read_count = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal active, max_active
            if request.url.path == "/api/ingestion/publications/batches":
                return httpx.Response(200, json=self._batch_response(request), request=request)
            if request.url.path == "/api/ingestion/publications/objects/plan":
                plans_ready.wait()
                return httpx.Response(
                    200, json=self._plan_response(request, upload=True), request=request
                )
            if request.method == "PUT":
                with lock:
                    active += 1
                    max_active = max(max_active, active)
                    if active >= 3:
                        slots_full.set()
                try:
                    self.assertTrue(release.wait(timeout=5), "uploads were not released")
                finally:
                    with lock:
                        active -= 1
                return httpx.Response(200, json=self._upload_response(request), request=request)
            raise AssertionError(f"unexpected sync request: {request.url}")

        with TemporaryDirectory() as temp:
            store = self._store(Path(temp))
            client = httpx.Client(transport=httpx.MockTransport(handler))
            sync = IngestionSyncClient(
                store.database,
                store.data_dir,
                self.server,
                self.ingestion_secret,
                http_client=client,
            )
            original_read = sync._object_bytes

            def read_object(*args, **kwargs):
                nonlocal read_count
                with lock:
                    read_count += 1
                return original_read(*args, **kwargs)

            sync._object_bytes = read_object
            try:
                for number in range(3):
                    store.enqueue_article_for_sync(self._article(number))
                with ThreadPoolExecutor(max_workers=1) as runner:
                    future = runner.submit(
                        sync.sync,
                        options=SyncOptions(
                            batch_size=1, batch_concurrency=3, object_concurrency=3
                        ),
                    )
                    try:
                        self.assertTrue(slots_full.wait(timeout=5), "upload slots did not fill")
                        with lock:
                            # All slots are blocked in PUT; queued objects must
                            # not have read or retained their body bytes yet.
                            self.assertEqual(read_count, 3)
                            self.assertEqual(max_active, 3)
                    finally:
                        release.set()
                    summary = future.result(timeout=5)
                self.assertEqual(summary["acked"], 3)
                self.assertEqual(summary["failed"], 0)
                self.assertEqual(read_count, 6)
                self.assertEqual(max_active, 3)
            finally:
                release.set()
                sync.close()
                client.close()
                store.close()

    def test_concurrent_object_failures_propagate_in_plan_order(self) -> None:
        high_failure_finished = threading.Event()

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/ingestion/publications/batches":
                return httpx.Response(200, json=self._batch_response(request), request=request)
            if request.url.path == "/api/ingestion/publications/objects/plan":
                return httpx.Response(
                    200,
                    json=self._plan_response(request, upload=True),
                    request=request,
                )
            if request.url.path.startswith("/api/ingestion/publications/objects/"):
                kind = request.url.path.rsplit("/", 3)[-2]
                if kind == "body_markdown":
                    high_failure_finished.set()
                    return httpx.Response(
                        403,
                        json={"error": "forbidden"},
                        request=request,
                    )
                if kind == "body_html":
                    if not high_failure_finished.wait(timeout=5):
                        raise AssertionError("object uploads did not run concurrently")
                    return httpx.Response(
                        400,
                        json={"error": "invalid_request"},
                        request=request,
                    )
            raise AssertionError(f"unexpected sync request: {request.url}")

        with TemporaryDirectory() as temp:
            root = Path(temp)
            store = self._store(root)
            client = httpx.Client(transport=httpx.MockTransport(handler))
            try:
                store.enqueue_article_for_sync(self._article(12))
                sync = IngestionSyncClient(
                    store.database,
                    store.data_dir,
                    self.server,
                    self.ingestion_secret,
                    http_client=client,
                )
                summary = sync.sync(options=SyncOptions(object_concurrency=2))
                self.assertEqual(summary["failed"], 1)
                with store.database.session_factory() as session:
                    batch = session.scalar(select(SyncBatch))
                    self.assertEqual(batch.last_error, "invalid_request")
            finally:
                sync.close()
                store.close()

    def test_duplicate_url_revisions_use_triple_result_identity(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/ingestion/publications/batches":
                return httpx.Response(200, json=self._batch_response(request), request=request)
            if request.url.path == "/api/ingestion/publications/objects/plan":
                return httpx.Response(
                    200, json=self._plan_response(request, upload=False), request=request
                )
            raise AssertionError(f"unexpected request: {request.url}")

        with TemporaryDirectory() as temp:
            root = Path(temp)
            store = self._store(root)
            client = httpx.Client(transport=httpx.MockTransport(handler))
            try:
                first = self._article(6)
                second = self._article(6)
                second.title = "Revised notice"
                second.body_text = "Revised text"
                second.body_html = "<p>Revised HTML</p>"
                second.body_markdown = "Revised markdown"
                store.enqueue_article_for_sync(first)
                sync = IngestionSyncClient(
                    store.database,
                    store.data_dir,
                    self.server,
                    self.ingestion_secret,
                    http_client=client,
                )
                summary = sync.sync()
                self.assertEqual(summary["acked"], 1)
                # Fresh-first coalescing keeps only the newest pending event
                # per identity, so the revision is enqueued after the first
                # revision has been delivered: both revisions still reach the
                # server, disambiguated by the (source, url, revision) triple.
                store.enqueue_article_for_sync(second)
                summary = sync.sync()
                self.assertEqual(summary["acked"], 1)
                with store.database.session_factory() as session:
                    self.assertEqual(
                        session.scalar(select(func.count()).select_from(SyncBatchItem)),
                        2,
                    )
                    self.assertEqual(
                        {row.status for row in session.scalars(select(SyncOutbox)).all()},
                        {"acked"},
                    )
            finally:
                sync.close()
                store.close()

    def test_lost_batch_response_retries_same_idempotent_request(self) -> None:
        requests: list[httpx.Request] = []
        sleeps: list[float] = []
        first = True

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal first
            if request.url.path == "/api/ingestion/publications/batches":
                requests.append(request)
                if first:
                    first = False
                    raise httpx.ReadError("response lost", request=request)
                return httpx.Response(200, json=self._batch_response(request), request=request)
            if request.url.path == "/api/ingestion/publications/objects/plan":
                return httpx.Response(
                    200, json=self._plan_response(request, upload=False), request=request
                )
            raise AssertionError(f"unexpected request: {request.url}")

        with TemporaryDirectory() as temp:
            root = Path(temp)
            store = self._store(root)
            client = httpx.Client(transport=httpx.MockTransport(handler))
            try:
                store.enqueue_article_for_sync(self._article(3))
                sync = IngestionSyncClient(
                    store.database,
                    store.data_dir,
                    self.server,
                    self.ingestion_secret,
                    http_client=client,
                    sleep=sleeps.append,
                )
                summary = sync.sync(options=SyncOptions(max_retries=1))
                self.assertEqual(summary["acked"], 1)
                self.assertEqual(len(requests), 2)
                self.assertEqual(
                    requests[0].headers["Idempotency-Key"],
                    requests[1].headers["Idempotency-Key"],
                )
                self.assertEqual(requests[0].content, requests[1].content)
                self.assertEqual(sleeps, [1])
            finally:
                sync.close()
                store.close()

    def test_nonretryable_response_persists_sanitized_body_excerpt(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                400,
                json={
                    "error": "invalid_batch",
                    "message": f"contains {self.ingestion_secret} and detail",
                },
                request=request,
            )

        with TemporaryDirectory() as temp:
            root = Path(temp)
            store = self._store(root)
            client = httpx.Client(transport=httpx.MockTransport(handler))
            try:
                store.enqueue_article_for_sync(self._article(4))
                sync = IngestionSyncClient(
                    store.database,
                    store.data_dir,
                    self.server,
                    self.ingestion_secret,
                    http_client=client,
                )
                summary = sync.sync()
                self.assertEqual(summary["failed"], 1)
                with store.database.session_factory() as session:
                    batch = session.scalar(select(SyncBatch))
                    row = session.scalar(select(SyncOutbox))
                    self.assertEqual(batch.status, "failed")
                    self.assertEqual(batch.last_error, "invalid_batch")
                    persisted = json.loads(batch.response_json)
                    self.assertEqual(persisted["error"], "invalid_batch")
                    self.assertIn("[redacted]", persisted["detail"])
                    self.assertNotIn(self.ingestion_secret, batch.response_json)
                    self.assertEqual(row.last_error, "invalid_batch")
                    self.assertNotIn(self.ingestion_secret, row.payload_json)
            finally:
                sync.close()
                store.close()

    def test_permanent_failure_does_not_stop_claiming_remaining_events(self) -> None:
        batch_calls = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal batch_calls
            if request.url.path != "/api/ingestion/publications/batches":
                raise AssertionError(f"no follow-up request expected: {request.url}")
            batch_calls += 1
            return httpx.Response(
                403,
                json={"error": "forbidden", "message": "do not persist this detail"},
                request=request,
            )

        with TemporaryDirectory() as temp:
            root = Path(temp)
            store = self._store(root)
            client = httpx.Client(transport=httpx.MockTransport(handler))
            try:
                store.enqueue_article_for_sync(self._article(7))
                store.enqueue_article_for_sync(self._article(8))
                sync = IngestionSyncClient(
                    store.database,
                    store.data_dir,
                    self.server,
                    self.ingestion_secret,
                    http_client=client,
                )
                summary = sync.sync(options=SyncOptions(batch_size=1))
                self.assertEqual(batch_calls, 2)
                self.assertEqual(summary["batches"], 2)
                self.assertEqual(summary["failed"], 2)
                self.assertEqual(summary["status"], "completed")
                with store.database.session_factory() as session:
                    rows = session.scalars(select(SyncOutbox).order_by(SyncOutbox.entity_key)).all()
                    self.assertEqual({row.status for row in rows}, {"failed"})
                    self.assertEqual(sum(row.batch_id is not None for row in rows), 2)
            finally:
                sync.close()
                store.close()

    def test_object_bytes_resolves_legacy_cwd_relative_manifest_paths(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            work = root / "repo"
            work.mkdir()
            previous_cwd = Path.cwd()
            os.chdir(work)
            try:
                store = Store("data/crawler.sqlite", "data")
                store.add_source(self._source())
                store.enqueue_article_for_sync(self._article(11))
            finally:
                os.chdir(previous_cwd)
            try:
                with store.database.session_factory() as session:
                    row = session.scalar(select(SyncOutbox))
                manifest = LocalObjectManifest.model_validate(
                    json.loads(row.object_manifest_json)[0]
                )
                self.assertFalse(Path(manifest.local_path).is_absolute())
                sync = IngestionSyncClient(
                    store.database,
                    work / "data",
                    self.server,
                    self.ingestion_secret,
                )
                try:
                    os.chdir(root)
                    body = sync._object_bytes(
                        BatchObject(row.event_id, manifest), batch_id="unused-spooled-batch"
                    )
                    nested = manifest.model_copy(
                        update={"local_path": str(Path("repo") / manifest.local_path)}
                    )
                    self.assertEqual(
                        sync._object_bytes(
                            BatchObject(row.event_id, nested), batch_id="unused-spooled-batch"
                        ),
                        body,
                    )
                finally:
                    os.chdir(previous_cwd)
                    sync.close()
                self.assertEqual(hashlib.sha256(body).hexdigest(), manifest.sha256)
            finally:
                store.close()

    def test_mutated_object_is_never_uploaded_or_acked(self) -> None:
        uploaded: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/ingestion/publications/batches":
                return httpx.Response(200, json=self._batch_response(request), request=request)
            if request.url.path == "/api/ingestion/publications/objects/plan":
                return httpx.Response(
                    200, json=self._plan_response(request, upload=True), request=request
                )
            if request.url.path.startswith("/api/ingestion/publications/objects/"):
                sha = request.url.path.rsplit("/", 1)[-1]
                self.assertEqual(hashlib.sha256(request.content).hexdigest(), sha)
                uploaded.append(sha)
                return httpx.Response(200, json=self._upload_response(request), request=request)
            raise AssertionError(f"unexpected request: {request.url}")

        with TemporaryDirectory() as temp:
            root = Path(temp)
            store = self._store(root)
            client = httpx.Client(transport=httpx.MockTransport(handler))
            try:
                store.enqueue_article_for_sync(self._article(5))
                with store.database.session_factory() as session:
                    row = session.scalar(select(SyncOutbox))
                    manifest = json.loads(row.object_manifest_json)[0]
                    path = Path(manifest["local_path"])
                path.write_bytes(b"changed after spool")
                sync = IngestionSyncClient(
                    store.database,
                    store.data_dir,
                    self.server,
                    self.ingestion_secret,
                    http_client=client,
                )
                summary = sync.sync(options=SyncOptions(max_retries=0))
                self.assertEqual(summary["failed"], 1)
                self.assertEqual(summary["acked"], 0)
                self.assertNotIn(manifest["sha256"], uploaded)
                with store.database.session_factory() as session:
                    batch = session.scalar(select(SyncBatch))
                    self.assertEqual(batch.last_error, "immutable_object_changed")
            finally:
                sync.close()
                store.close()

    def test_missing_spool_file_falls_back_to_archived_body(self) -> None:
        uploaded: list[bytes] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/ingestion/publications/batches":
                return httpx.Response(200, json=self._batch_response(request), request=request)
            if request.url.path == "/api/ingestion/publications/objects/plan":
                return httpx.Response(
                    200, json=self._plan_response(request, upload=True), request=request
                )
            if request.url.path.startswith("/api/ingestion/publications/objects/"):
                self.assertEqual(
                    hashlib.sha256(request.content).hexdigest(), request.url.path.rsplit("/", 1)[-1]
                )
                uploaded.append(request.content)
                return httpx.Response(200, json=self._upload_response(request), request=request)
            raise AssertionError(f"unexpected request: {request.url}")

        for separate in (False, True):
            with (
                self.subTest(separate=separate),
                TemporaryDirectory() as temp,
                closing(self._store(Path(temp))) as store,
                (
                    closing(self._store(Path(temp) / "archive")) if separate else nullcontext(store)
                ) as archive,
                httpx.Client(transport=httpx.MockTransport(handler)) as client,
            ):
                uploaded.clear()
                bodies = []
                for number in range(4):
                    article = self._article(number)
                    if number < 2:
                        article.body_markdown = "Shared Markdown"
                    bodies.extend([article.body_html, article.body_markdown])
                    archive.save_article(article)
                    store.enqueue_article_for_sync(article)
                with store.database.session_factory() as session:
                    for raw in session.scalars(select(SyncOutbox.object_manifest_json)):
                        for manifest in json.loads(raw):
                            Path(manifest["local_path"]).unlink(missing_ok=True)
                sync = IngestionSyncClient(
                    store.database,
                    store.data_dir,
                    self.server,
                    self.ingestion_secret,
                    http_client=client,
                    archive_database=archive.database,
                )
                with (
                    closing(sync),
                    patch("ustc_crawler.models.sanitize_text", wraps=sanitize_text) as sanitize,
                ):
                    summary = sync.sync(options=SyncOptions(max_retries=0, object_concurrency=1))
                self.assertEqual(summary["failed"], 0)
                self.assertEqual(summary["acked"], 1)
                # Read each owner's body once, even for aliases, then upload each digest once.
                self.assertCountEqual([call.args[0] for call in sanitize.call_args_list], bodies)
                self.assertCountEqual(uploaded, {body.encode() for body in bodies})

    def test_sigterm_preserves_uploads_and_replays_after_retry_or_archive_work(self) -> None:
        for phase in ("upload", "retry", "archive"):
            with self.subTest(phase=phase), TemporaryDirectory() as temp:
                store = self._store(Path(temp))
                stopping = True
                puts: list[str] = []
                requests: list[bytes] = []
                timers: list[threading.Timer] = []

                def interrupt() -> None:
                    os.kill(os.getpid(), signal.SIGTERM)

                def handler(request: httpx.Request) -> httpx.Response:
                    if request.url.path == "/api/ingestion/publications/batches":
                        requests.append(request.content)
                        return httpx.Response(200, json=self._batch_response(request))
                    if request.url.path == "/api/ingestion/publications/objects/plan":
                        return httpx.Response(200, json=self._plan_response(request, upload=True))
                    if request.method == "PUT":
                        puts.append(request.url.path)
                        if stopping and len(puts) == 1:
                            if phase == "retry":
                                timer = threading.Timer(0.05, interrupt)
                                timers.append(timer)
                                timer.start()
                                return httpx.Response(429, headers={"Retry-After": "2"})
                            if phase == "upload":
                                interrupt()
                                # Let the main thread handle the real signal
                                # before this in-flight response completes.
                                time.sleep(0.05)
                        return httpx.Response(200, json=self._upload_response(request))
                    raise AssertionError(f"unexpected request: {request.url}")

                archive_reads = 0

                def interrupt_archive(_connection, _cursor, statement, *_args):
                    nonlocal archive_reads
                    if stopping and statement.startswith("SELECT articles.body_"):
                        archive_reads += 1
                        interrupt()
                        time.sleep(0.05)

                http = httpx.Client(transport=httpx.MockTransport(handler))
                sync = IngestionSyncClient(
                    store.database,
                    store.data_dir,
                    self.server,
                    self.ingestion_secret,
                    http_client=http,
                )
                before = signal.getsignal(signal.SIGTERM)
                try:
                    for number in range(2):
                        store.save_article_and_enqueue_for_sync(self._article(number))
                    if phase == "archive":
                        with store.database.session_factory() as session:
                            for row in session.scalars(select(SyncOutbox)):
                                for manifest in json.loads(row.object_manifest_json):
                                    Path(manifest["local_path"]).unlink()
                        event.listen(
                            store.database.engine, "before_cursor_execute", interrupt_archive
                        )
                    started = time.monotonic()
                    summary = sync.sync(options=SyncOptions(batch_size=1, object_concurrency=1))
                    elapsed = time.monotonic() - started
                    self.assertLess(elapsed, 1.5)
                    self.assertEqual(summary["status"], "partial")
                    self.assertEqual(summary["acked"], 0)
                    self.assertEqual(summary["failed"], 0)
                    self.assertEqual(summary["pending"], 1)
                    self.assertEqual(len(puts), 0 if phase == "archive" else 1)
                    if phase == "archive":
                        self.assertEqual(archive_reads, 1)
                    with store.database.session_factory() as session:
                        batch = session.scalar(select(SyncBatch))
                        self.assertEqual(batch.status, "uploading")
                        self.assertEqual(batch.last_error, "sync_interrupted")
                        self.assertEqual(
                            sorted(row.status for row in session.scalars(select(SyncOutbox))),
                            ["pending", "uploading"],
                        )
                        run = session.get(SyncRun, summary["runId"])
                        self.assertEqual(run.status, "partial")
                        self.assertIsNotNone(run.finished_at)
                    self.assertEqual(signal.getsignal(signal.SIGTERM), before)

                    # Reuse the client: cancellation must be cleared and the
                    # interrupted immutable request must be replayed unchanged.
                    stopping = False
                    recovered = sync.sync(options=SyncOptions(batch_size=1, object_concurrency=1))
                    self.assertEqual(recovered["acked"], 2)
                    self.assertEqual(recovered["replayed"], 1)
                    self.assertEqual(requests[0], requests[1])
                finally:
                    for timer in timers:
                        timer.cancel()
                        timer.join()
                    if phase == "archive":
                        event.remove(
                            store.database.engine, "before_cursor_execute", interrupt_archive
                        )
                    http.close()
                    sync.close()
                    store.close()

    def test_item_result_parses_optional_objects_needing_upload(self) -> None:
        base = {
            "sourceId": "source",
            "canonicalUrl": "https://example.edu/news/1",
            "revisionHash": "a" * 64,
            "status": "unchanged",
            "publicationId": "publication-id",
            "revisionId": "revision-id",
        }
        without = IngestionItemResult.model_validate(base)
        self.assertIsNone(without.objects_needing_upload)
        with_field = IngestionItemResult.model_validate(
            base
            | {
                "objectsNeedingUpload": [
                    {"kind": "body_html", "sha256": "b" * 64},
                    {"kind": "media", "sha256": "c" * 64},
                ]
            }
        )
        self.assertEqual(
            [(item.kind, item.sha256) for item in with_field.objects_needing_upload],
            [("body_html", "b" * 64), ("media", "c" * 64)],
        )

    def _manifest_shas(self, store: Store) -> dict[str, str]:
        with store.database.session_factory() as session:
            rows = session.scalars(select(SyncOutbox)).all()
        shas: dict[str, str] = {}
        for row in rows:
            for manifest in json.loads(row.object_manifest_json):
                shas.setdefault(manifest["kind"], manifest["sha256"])
        return shas

    def test_unchanged_item_objects_needing_upload_are_planned_and_uploaded(self) -> None:
        plan_requests: list[dict] = []
        upload_requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/ingestion/publications/batches":
                payload = json.loads(request.content)
                item = payload["items"][0]
                return httpx.Response(
                    200,
                    json={
                        "batchId": payload["batchId"],
                        "clientRunId": payload["clientRunId"],
                        "payloadDigest": hashlib.sha256(request.content).hexdigest(),
                        "results": [
                            {
                                "sourceId": item["sourceId"],
                                "canonicalUrl": item["canonicalUrl"],
                                "revisionHash": item["revisionHash"],
                                "status": "unchanged",
                                "publicationId": "publication-id",
                                "revisionId": "revision-id",
                                "objectsNeedingUpload": [
                                    {"kind": "body_html", "sha256": body_html_sha}
                                ],
                            }
                        ],
                    },
                    request=request,
                )
            if request.url.path == "/api/ingestion/publications/objects/plan":
                plan_requests.append(json.loads(request.content))
                return httpx.Response(
                    200, json=self._plan_response(request, upload=True), request=request
                )
            if request.url.path.startswith("/api/ingestion/publications/objects/"):
                upload_requests.append(request)
                return httpx.Response(200, json=self._upload_response(request), request=request)
            raise AssertionError(f"unexpected sync request: {request.url}")

        with TemporaryDirectory() as temp:
            root = Path(temp)
            store = self._store(root)
            client = httpx.Client(transport=httpx.MockTransport(handler))
            try:
                store.enqueue_article_for_sync(self._article(1))
                body_html_sha = self._manifest_shas(store)["body_html"]
                sync = IngestionSyncClient(
                    store.database,
                    store.data_dir,
                    self.server,
                    self.ingestion_secret,
                    http_client=client,
                )
                try:
                    summary = sync.sync()
                finally:
                    sync.close()

                self.assertEqual(summary["acked"], 1)
                self.assertEqual(summary["failed"], 0)
                self.assertEqual(
                    [(o["kind"], o["sha256"]) for o in plan_requests[0]["objects"]],
                    [("body_html", body_html_sha)],
                )
                self.assertEqual(len(upload_requests), 1)
                self.assertIn(body_html_sha, upload_requests[0].url.path)
                with store.database.session_factory() as session:
                    batch = session.scalar(select(SyncBatch))
                    self.assertEqual(batch.status, "acked")
            finally:
                store.close()

    def test_objects_needing_upload_dedupes_with_normal_uploads(self) -> None:
        plan_requests: list[dict] = []
        upload_requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/ingestion/publications/batches":
                payload = json.loads(request.content)
                results = []
                for item in payload["items"]:
                    result = {
                        "sourceId": item["sourceId"],
                        "canonicalUrl": item["canonicalUrl"],
                        "revisionHash": item["revisionHash"],
                        "status": "created",
                        "publicationId": "publication-id",
                        "revisionId": "revision-id",
                    }
                    if item["canonicalUrl"].endswith("/2"):
                        result["status"] = "unchanged"
                        result["objectsNeedingUpload"] = [
                            {"kind": "body_html", "sha256": shared["body_html"]},
                            {"kind": "body_markdown", "sha256": shared["body_markdown"]},
                        ]
                    results.append(result)
                return httpx.Response(
                    200,
                    json={
                        "batchId": payload["batchId"],
                        "clientRunId": payload["clientRunId"],
                        "payloadDigest": hashlib.sha256(request.content).hexdigest(),
                        "results": results,
                    },
                    request=request,
                )
            if request.url.path == "/api/ingestion/publications/objects/plan":
                plan_requests.append(json.loads(request.content))
                return httpx.Response(
                    200, json=self._plan_response(request, upload=True), request=request
                )
            if request.url.path.startswith("/api/ingestion/publications/objects/"):
                upload_requests.append(request)
                return httpx.Response(200, json=self._upload_response(request), request=request)
            raise AssertionError(f"unexpected sync request: {request.url}")

        with TemporaryDirectory() as temp:
            root = Path(temp)
            store = self._store(root)
            client = httpx.Client(transport=httpx.MockTransport(handler))
            try:
                first = self._article(1)
                second = self._article(2)
                second.body_html = first.body_html
                second.body_markdown = first.body_markdown
                store.enqueue_article_for_sync(first)
                store.enqueue_article_for_sync(second)
                shared = self._manifest_shas(store)
                sync = IngestionSyncClient(
                    store.database,
                    store.data_dir,
                    self.server,
                    self.ingestion_secret,
                    http_client=client,
                )
                try:
                    summary = sync.sync(options=SyncOptions(batch_size=2))
                finally:
                    sync.close()

                self.assertEqual(summary["acked"], 1)
                self.assertEqual(summary["failed"], 0)
                planned = [(o["kind"], o["sha256"]) for r in plan_requests for o in r["objects"]]
                self.assertEqual(len(planned), len(set(planned)))
                self.assertEqual(len(planned), 2)
                self.assertEqual(len(upload_requests), 2)
            finally:
                store.close()

    def test_objects_needing_upload_unknown_object_fails_closed(self) -> None:
        plan_requests: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/ingestion/publications/batches":
                payload = json.loads(request.content)
                item = payload["items"][0]
                return httpx.Response(
                    200,
                    json={
                        "batchId": payload["batchId"],
                        "clientRunId": payload["clientRunId"],
                        "payloadDigest": hashlib.sha256(request.content).hexdigest(),
                        "results": [
                            {
                                "sourceId": item["sourceId"],
                                "canonicalUrl": item["canonicalUrl"],
                                "revisionHash": item["revisionHash"],
                                "status": "unchanged",
                                "publicationId": "publication-id",
                                "revisionId": "revision-id",
                                "objectsNeedingUpload": [{"kind": "media", "sha256": "f" * 64}],
                            }
                        ],
                    },
                    request=request,
                )
            if request.url.path == "/api/ingestion/publications/objects/plan":
                plan_requests.append(json.loads(request.content))
                return httpx.Response(
                    200, json=self._plan_response(request, upload=True), request=request
                )
            raise AssertionError(f"unexpected sync request: {request.url}")

        with TemporaryDirectory() as temp:
            root = Path(temp)
            store = self._store(root)
            client = httpx.Client(transport=httpx.MockTransport(handler))
            try:
                store.enqueue_article_for_sync(self._article(1))
                sync = IngestionSyncClient(
                    store.database,
                    store.data_dir,
                    self.server,
                    self.ingestion_secret,
                    http_client=client,
                )
                try:
                    summary = sync.sync()
                finally:
                    sync.close()

                self.assertEqual(summary["failed"], 1)
                self.assertEqual(plan_requests, [])
                with store.database.session_factory() as session:
                    batch = session.scalar(select(SyncBatch))
                    self.assertEqual(batch.status, "failed")
                    self.assertEqual(batch.last_error, "objects_needing_upload_mismatch")
            finally:
                store.close()

    def test_backfill_is_keyset_paginated_and_idempotent_without_network(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            store = self._store(root)
            try:
                source_descriptor_calls = 0
                original_source_descriptor = store.source_descriptor

                def counted_source_descriptor(source_id: str):
                    nonlocal source_descriptor_calls
                    source_descriptor_calls += 1
                    return original_source_descriptor(source_id)

                store.source_descriptor = counted_source_descriptor
                for number in range(1, 4):
                    article = self._article(number)
                    with store.database.session_factory.begin() as session:
                        Store._save_article_record(
                            session,
                            article,
                            hashlib.sha256(article.body_text.encode()).hexdigest(),
                            f"2026-08-20T00:00:0{number}+08:00",
                        )
                first = sync_backfill(store, chunk_size=1)
                self.assertEqual(source_descriptor_calls, 1)
                second = sync_backfill(store, chunk_size=1)
                self.assertEqual(source_descriptor_calls, 2)
                self.assertEqual(first, {"scanned": 3, "enqueued": 3, "errors": 0})
                self.assertEqual(second, {"scanned": 3, "enqueued": 0, "errors": 0})
                with store.database.session_factory() as session:
                    self.assertEqual(
                        session.scalar(select(func.count()).select_from(SyncOutbox)),
                        3,
                    )
            finally:
                store.close()

    def test_backfill_separate_outbox_preserves_missing_only_policy_on_replay(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            store = self._store(root)
            repair = Store(root / "repair.sqlite", root / "repair-data")
            try:
                article = self._article(1)
                with store.database.session_factory.begin() as session:
                    Store._save_article_record(
                        session,
                        article,
                        hashlib.sha256(article.body_text.encode()).hexdigest(),
                        "2026-08-20T00:00:00+08:00",
                    )
                repair_outbox = IngestionOutbox(repair.database)
                self.assertEqual(
                    sync_backfill(store, outbox=repair_outbox),
                    {"scanned": 1, "enqueued": 1, "errors": 0},
                )
                with store.database.session_factory() as session:
                    self.assertEqual(
                        session.scalar(select(func.count()).select_from(SyncOutbox)),
                        0,
                    )
                batch = repair_outbox.build_batch(
                    run_id="repair-run",
                    batch_id="repair-batch",
                    producer_version="test",
                    observed_at="2026-08-20",
                    missing_only=True,
                )
                assert batch is not None
                self.assertEqual(batch.payload_dict()["revisionPolicy"], "missingOnly")
                replayed = repair_outbox.build_batch(
                    run_id="repair-run",
                    batch_id="repair-batch",
                    producer_version="test",
                    observed_at="2026-08-20",
                )
                assert replayed is not None
                self.assertEqual(replayed.payload_bytes(), batch.payload_bytes())
                entry = repair_outbox.batch_object_entries("repair-batch")[0]
                Path(entry.manifest.local_path).unlink()
                client = IngestionSyncClient(
                    repair.database,
                    root / "repair-data",
                    self.server,
                    self.ingestion_secret,
                    archive_database=store.database,
                )
                try:
                    self.assertEqual(
                        client._object_bytes(entry, batch_id="repair-batch"),
                        article.body_html.encode(),
                    )
                finally:
                    client.close()
            finally:
                store.close()
                repair.close()

    def test_backfill_supports_source_cursor_and_limit_for_historical_repair(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            store = self._store(root)
            try:
                articles = [self._article(number) for number in range(1, 4)]
                for article in articles:
                    with store.database.session_factory.begin() as session:
                        Store._save_article_record(
                            session,
                            article,
                            hashlib.sha256(article.body_text.encode()).hexdigest(),
                            "2026-08-20T00:00:00+08:00",
                        )

                first = sync_backfill(
                    store,
                    chunk_size=10,
                    source_ids={"source"},
                    limit=1,
                )
                self.assertEqual(first, {"scanned": 1, "enqueued": 1, "errors": 0})
                second = sync_backfill(
                    store,
                    chunk_size=10,
                    source_ids={"source"},
                    after_url=articles[0].url,
                    limit=1,
                )
                self.assertEqual(second, {"scanned": 1, "enqueued": 1, "errors": 0})
                with store.database.session_factory() as session:
                    self.assertEqual(
                        session.scalar(select(func.count()).select_from(SyncOutbox)), 2
                    )
            finally:
                store.close()

    def test_snapshot_does_not_recover_images_only_from_legacy_media_linkage(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            store = self._store(root)
            try:
                article = self._article(1)
                store.save_article(article)
                image = ImageRef(url="https://example.edu/uploads/old.png", alt="旧图片")
                self.assertIsNotNone(
                    store.save_media(
                        image,
                        b"old image",
                        "image/png",
                        article.url,
                        article.source_page_url,
                    )
                )
                snapshots = store.sync_article_snapshot_page(limit=1)
                self.assertEqual(snapshots[0].article.images, [])
                self.assertEqual(
                    sync_backfill(store),
                    {"scanned": 1, "enqueued": 1, "errors": 0},
                )
                with store.database.session_factory() as session:
                    payload = json.loads(session.scalar(select(SyncOutbox.payload_json)))
                self.assertEqual(payload["imageSources"], {})
            finally:
                store.close()

    def test_backfill_bulk_snapshot_preserves_sources_without_sync_media_upload(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            store = self._store(root)
            try:
                shared_image = ImageRef(
                    url="https://example.edu/uploads/shared.png",
                    alt="shared",
                    title="Shared image",
                    caption="A shared image",
                )
                articles = [self._article(1), self._article(2)]
                for article in articles:
                    article.images = [shared_image]
                    article.body_html += f'<p><img src="{shared_image.url}" alt="shared"></p>'
                    store.save_article(article)
                media_path = store.save_media(
                    shared_image,
                    b"shared image bytes",
                    "image/png",
                    articles[0].url,
                    articles[0].source_page_url,
                )
                assert media_path is not None
                store.link_media(shared_image, articles[1].url, articles[1].source_page_url)
                with store.database.session_factory.begin() as session:
                    session.get(Media, shared_image.url).article_url = None
                asset_url = "https://example.edu/files/guide.pdf"
                asset_path = store.save_asset(
                    url=asset_url,
                    source_url=articles[1].url,
                    body=b"%PDF-guide",
                    mime_type="application/pdf",
                )
                assert asset_path is not None

                snapshots = store.sync_article_snapshot_page(limit=2)
                self.assertEqual(
                    [snapshot.article.url for snapshot in snapshots],
                    sorted(article.url for article in articles),
                )
                self.assertEqual(
                    snapshots[1].asset_paths[asset_url],
                    (str(asset_path), "application/pdf"),
                )

                self.assertEqual(
                    sync_backfill(store, chunk_size=2),
                    {"scanned": 2, "enqueued": 2, "errors": 0},
                )
                with store.database.session_factory() as session:
                    actual_rows = {
                        json.loads(row.payload_json)["canonicalUrl"]: row
                        for row in session.scalars(select(SyncOutbox)).all()
                    }
                for snapshot in snapshots:
                    article = snapshot.article
                    local_objects = spool_article_objects(
                        article,
                        store.data_dir,
                        asset_paths=store.asset_paths_for_article(
                            article.url,
                            article.source_page_url,
                        ),
                    )
                    expected = build_publication(
                        article,
                        objects=[wire_manifest(item) for item in local_objects],
                    )
                    actual_payload = json.loads(actual_rows[article.url].payload_json)
                    expected_payload = expected.model_dump(
                        by_alias=True,
                        mode="json",
                        exclude_none=True,
                    )
                    # Backfill observations are intentionally generated at
                    # enqueue time; all immutable publication fields must be
                    # identical to the pre-optimization snapshot.
                    expected_payload["observedAt"] = actual_payload["observedAt"]
                    self.assertEqual(actual_payload, expected_payload)
                    self.assertEqual(
                        json.loads(actual_rows[article.url].object_manifest_json),
                        [item.model_dump(mode="json") for item in local_objects],
                    )
                    self.assertEqual(
                        actual_payload["imageSources"][
                            hashlib.sha256(shared_image.url.encode()).hexdigest()
                        ],
                        shared_image.url,
                    )
                    self.assertNotIn(
                        "media",
                        {
                            item["kind"]
                            for item in json.loads(actual_rows[article.url].object_manifest_json)
                        },
                    )
            finally:
                store.close()

    def test_bulk_snapshot_query_count_is_bounded_and_keyset_order_is_stable(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            store = self._store(root)
            try:
                for number in range(10, 0, -1):
                    article = self._article(number)
                    with store.database.session_factory.begin() as session:
                        Store._save_article_record(
                            session,
                            article,
                            hashlib.sha256(article.body_text.encode()).hexdigest(),
                            f"2026-08-20T00:00:{number:02d}+08:00",
                        )

                statements: list[str] = []

                def count_selects(
                    _connection, _cursor, statement, _parameters, _context, _executemany
                ):
                    if statement.lstrip().upper().startswith("SELECT"):
                        statements.append(statement)

                event.listen(store.database.engine, "before_cursor_execute", count_selects)
                try:
                    first = store.sync_article_snapshot_page(limit=10)
                finally:
                    event.remove(store.database.engine, "before_cursor_execute", count_selects)

                self.assertEqual(len(first), 10)
                self.assertEqual(
                    [snapshot.article.url for snapshot in first],
                    sorted(snapshot.article.url for snapshot in first),
                )
                self.assertEqual(len(statements), 2)
                self.assertEqual(
                    [
                        snapshot.article.url
                        for snapshot in store.sync_article_snapshot_page(first[-1].article.url)
                    ],
                    [],
                )
            finally:
                store.close()

    def test_discovery_only_article_is_archived_without_an_outbox_event(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            store = Store(root / "crawler.sqlite", root / "data")
            try:
                source = self._discovery_source()
                store.add_source(source)
                article = self._article(20)
                article.source_id = source.id

                store.save_article_and_enqueue_for_sync(article)
                self.assertTrue(store.article_exists(article.url))
                self.assertIsNone(store.enqueue_article_for_sync(article))
                with store.database.session_factory() as session:
                    self.assertEqual(
                        session.scalar(select(func.count()).select_from(SyncOutbox)),
                        0,
                    )
            finally:
                store.close()

    def test_backfill_skips_discovery_only_articles(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            store = Store(root / "crawler.sqlite", root / "data")
            try:
                regular = self._source()
                discovery = self._discovery_source()
                store.add_sources([regular, discovery])
                for number, source_id in ((21, regular.id), (22, discovery.id)):
                    article = self._article(number)
                    article.source_id = source_id
                    with store.database.session_factory.begin() as session:
                        Store._save_article_record(
                            session,
                            article,
                            hashlib.sha256(article.body_text.encode()).hexdigest(),
                            f"2026-08-20T00:00:{number - 20:02d}+08:00",
                        )

                self.assertEqual(
                    sync_backfill(store, chunk_size=1),
                    {"scanned": 2, "enqueued": 1, "errors": 0},
                )
                self.assertEqual(
                    sync_backfill(store, chunk_size=1),
                    {"scanned": 2, "enqueued": 0, "errors": 0},
                )
                with store.database.session_factory() as session:
                    rows = session.scalars(select(SyncOutbox)).all()
                    self.assertEqual(len(rows), 1)
                    self.assertEqual(json.loads(rows[0].source_json)["id"], regular.id)
            finally:
                store.close()

    def test_same_revision_preserves_first_observation_timestamp(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            store = self._store(root)
            try:
                outbox = IngestionOutbox(store.database)
                article = self._article(9)
                source = store.source_descriptor("source")
                first_id, first_created = outbox.enqueue_article_with_status(
                    article,
                    store.data_dir,
                    source=source,
                    observed_at="2026-08-20T10:00:00+08:00",
                )
                second_id, second_created = outbox.enqueue_article_with_status(
                    article,
                    store.data_dir,
                    source=source,
                    observed_at="2026-08-21T10:00:00+08:00",
                )
                self.assertEqual(first_id, second_id)
                self.assertTrue(first_created)
                self.assertFalse(second_created)
                with store.database.session_factory() as session:
                    row = session.scalar(select(SyncOutbox))
                    self.assertEqual(
                        json.loads(row.payload_json)["observedAt"],
                        "2026-08-20T10:00:00+08:00",
                    )
            finally:
                store.close()

    def test_service_secret_is_read_from_environment_without_exposing_it(self) -> None:
        secret = ingestion_secret_from_environment(
            {"USTC_CRAWLER_INGESTION_SECRET": self.ingestion_secret}
        )
        self.assertEqual(secret, self.ingestion_secret)
        with self.assertRaisesRegex(SyncClientError, "missing_ingestion_secret") as raised:
            ingestion_secret_from_environment({})
        self.assertNotIn(self.ingestion_secret, str(raised.exception))

    def test_cli_exposes_service_sync_and_backfill_flags_without_auth_or_secret_args(self) -> None:
        parser = build_parser()
        args = parser.parse_args(
            [
                "sync",
                "--server",
                self.server,
                "--db",
                "db.sqlite",
                "--data-dir",
                "data",
            ]
        )
        self.assertEqual(args.command, "sync")
        self.assertEqual(args.server, self.server)
        self.assertEqual(args.object_concurrency, 8)
        self.assertEqual(args.batch_concurrency, DEFAULT_BATCH_CONCURRENCY)
        sync_parser = next(
            action.choices["sync"]
            for action in parser._actions
            if hasattr(action, "choices") and action.choices and "sync" in action.choices
        )
        self.assertIn("max: 100", sync_parser.format_help())
        self.assertIn("max: 64", sync_parser.format_help())
        self.assertIn(f"max: {MAX_BATCH_CONCURRENCY}", sync_parser.format_help())
        self.assertEqual(
            parser.parse_args(
                [
                    "sync",
                    "--server",
                    self.server,
                    "--object-concurrency",
                    "3",
                ]
            ).object_concurrency,
            3,
        )
        self.assertEqual(
            parser.parse_args(
                [
                    "sync",
                    "--server",
                    self.server,
                    "--batch-concurrency",
                    "3",
                ]
            ).batch_concurrency,
            3,
        )
        self.assertNotIn("auth", parser.format_help())
        self.assertIn("USTC_CRAWLER_INGESTION_SECRET", parser.format_help())
        self.assertEqual(
            parser.parse_args(["sync-backfill", "--db", "db.sqlite"]).command,
            "sync-backfill",
        )
        backfill_args = parser.parse_args(
            [
                "sync-backfill",
                "--source",
                "news",
                "--after-url",
                "https://example.edu/news/10",
                "--limit",
                "25",
            ]
        )
        self.assertEqual(backfill_args.source, ["news"])
        self.assertEqual(backfill_args.after_url, "https://example.edu/news/10")
        self.assertEqual(backfill_args.limit, 25)
        rebuild_args = parser.parse_args(
            [
                "rebuild-markdown",
                "--source",
                "news",
                "--after-url",
                "https://example.edu/news/10",
                "--limit",
                "25",
            ]
        )
        self.assertEqual(rebuild_args.command, "rebuild-markdown")
        self.assertEqual(rebuild_args.source, ["news"])
        self.assertEqual(rebuild_args.after_url, "https://example.edu/news/10")
        self.assertEqual(rebuild_args.limit, 25)


if __name__ == "__main__":
    unittest.main()
