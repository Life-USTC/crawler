"""Regression tests for sync pipeline hardening (Wave 1, stream S1)."""

from __future__ import annotations

import hashlib
import json
import os
import time
import unittest
from contextlib import closing, nullcontext
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
from sqlalchemy import event, select

from ustc_crawler import cli
from ustc_crawler.cli import _sigterm_as_keyboard_interrupt, build_parser, main
from ustc_crawler.db.models import SyncBatch, SyncBatchItem, SyncOutbox, SyncRun
from ustc_crawler.models import ArticleDocument, SourceConfig
from ustc_crawler.store import Store, article_bundle_path
from ustc_crawler.sync.client import (
    DeliveryResult,
    ImmutableObjectChangedError,
    IngestionSyncClient,
    SyncOptions,
)
from ustc_crawler.sync.models import (
    IngestionPublication,
    PublicationSourceDescriptor,
    TombstonePublication,
    build_ingestion_batch,
)
from ustc_crawler.sync.outbox import MAX_ERROR_DETAIL_CHARS, BatchObject, IngestionOutbox


class SyncHardeningTestCase(unittest.TestCase):
    server = "https://ingest.example.test"
    ingestion_secret = "machine-ingestion-secret"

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
    def _article(number: int, *, body_size: int = 0) -> ArticleDocument:
        url = f"https://example.edu/news/{number}"
        text = f"Text {number} " + ("x" * body_size if body_size else "")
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
            body_text=text,
            body_markdown=f"Markdown {number}",
            extraction_method="article",
            source_page_url=url,
        )

    def _store(self, root: Path) -> Store:
        store = Store(root / "crawler.sqlite", root / "data")
        store.add_source(self._source())
        return store

    def _insert_batch(
        self,
        store: Store,
        batch_id: str,
        *,
        count: int,
        batch_status: str,
        item_status: str,
        outbox_status: str,
        last_error: str | None = None,
        attempts: int = 0,
    ) -> None:
        """Persist a batch row with ``count`` linked outbox events and items."""

        source = store.source_descriptor("source")
        for number in range(count):
            store.save_article_and_enqueue_for_sync(self._article(number))
        with store.database.session_factory.begin() as session:
            rows = session.scalars(
                select(SyncOutbox).order_by(SyncOutbox.created_at, SyncOutbox.event_id)
            ).all()
            session.add(
                SyncBatch(
                    id=batch_id,
                    run_id=None,
                    client_run_id="old-run",
                    sources_json=json.dumps(
                        [source.model_dump(by_alias=True, mode="json")],
                        ensure_ascii=False,
                        sort_keys=True,
                    ),
                    observed_at="2026-08-20T00:00:00+08:00",
                    payload_sha256="a" * 64,
                    protocol_version="1",
                    producer_version="old-producer",
                    status=batch_status,
                    attempts=attempts,
                    last_error=last_error,
                    created_at="2026-08-20T00:00:00+08:00",
                    updated_at="2026-08-20T00:00:00+08:00",
                )
            )
            for row in rows:
                publication = json.loads(row.payload_json)
                row.batch_id = batch_id
                row.status = outbox_status
                session.add(
                    SyncBatchItem(
                        batch_id=batch_id,
                        item_key=row.event_id,
                        source_id=publication["sourceId"],
                        canonical_url=publication["canonicalUrl"],
                        revision_hash=publication["revisionHash"],
                        status=item_status,
                    )
                )


class BatchBudgetTests(SyncHardeningTestCase):
    @staticmethod
    def _notice(number: int) -> IngestionPublication:
        return IngestionPublication(
            sourceId="source",
            canonicalUrl=f"https://example.edu/news/{number}",
            observedAt="2026-08-20",
            revisionHash=f"{number:064x}",
            publicationType="notice",
            title=f"选课通知 {number}",
            bodyText='报名表 📅\n文件名："课表" \\ "A"',
            imageSources={},
            rawMetadata={"lines": ["\t", None, "公告"]},
        )

    def test_claim_respects_exact_wire_size_and_replays_the_selected_prefix(self) -> None:
        source = PublicationSourceDescriptor(id="source", name="教务处")
        other = PublicationSourceDescriptor(id="abc", name="学生中心")
        items = [
            self._notice(1),
            self._notice(2),
            TombstonePublication(
                sourceId=other.id,
                canonicalUrl="https://example.edu/news/3",
                observedAt="2026-08-20",
                revisionHash="c" * 64,
            ),
        ]
        for missing_only in (False, True):
            options = dict(
                producer_version="test",
                batch_id="batch",
                observed_at="2026-08-20",
                missing_only=missing_only,
            )
            full = build_ingestion_batch(
                items, sources=[other, source], client_run_id="run", **options
            )
            for short in (0, 1):
                with (
                    self.subTest(missing_only=missing_only, short=short),
                    TemporaryDirectory() as temp,
                    closing(self._store(Path(temp))) as store,
                ):
                    outbox = IngestionOutbox(store.database)
                    for i, item in enumerate(items):
                        event_id = outbox.enqueue_publication(
                            item,
                            source=source if i < 2 else other,
                            created_at=f"2026-08-20T00:00:0{3 - i}Z",
                        )
                    # Older snapshots may omit defaults and use ASCII escapes.
                    with store.database.session_factory.begin() as session:
                        row = session.get(SyncOutbox, event_id)
                        row.source_json = json.dumps({"id": other.id, "name": other.name})
                    limit = len(full.payload_bytes()) - short
                    batch = outbox.build_batch(run_id="run", max_payload_bytes=limit, **options)
                    self.assertEqual(batch.items, items[: 3 - short])
                    self.assertEqual(batch.sources, [source] if short else [other, source])
                    self.assertLessEqual(len(batch.payload_bytes()), limit)
                    if not short:
                        self.assertEqual(batch.payload_bytes(), full.payload_bytes())
                    replay = outbox.build_batch(run_id="run", **options)
                    self.assertEqual(replay.payload_bytes(), batch.payload_bytes())

    def test_rejected_source_is_not_claimed_and_conflicting_snapshots_stay_separate(self) -> None:
        with TemporaryDirectory() as temp, closing(self._store(Path(temp))) as store:
            outbox = IngestionOutbox(store.database)
            for i, name in enumerate(("Oversized", "Current", "Older")):
                item = self._notice(i)
                if i == 0:
                    item = item.model_copy(update={"body_text": "文" * 4000})
                outbox.enqueue_publication(
                    item,
                    source=PublicationSourceDescriptor(id="source", name=name),
                    created_at=f"2026-08-20T00:00:0{3 - i}Z",
                )
            for i, name in enumerate(("Current", "Older"), start=1):
                batch = outbox.build_batch(
                    run_id="run",
                    batch_id=f"batch-{i}",
                    observed_at="2026-08-20",
                    producer_version="test",
                    max_payload_bytes=4096,
                )
                self.assertEqual(batch.items, [self._notice(i)])
                self.assertEqual([source.name for source in batch.sources], [name])
            self.assertEqual(outbox.failed_event_count(), 1)


class PoisonPillTests(SyncHardeningTestCase):
    def test_oversized_event_is_failed_terminally_and_skipped(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            store = self._store(root)
            try:
                # The newer healthy item fits before the oversized event is inspected.
                store.enqueue_article_for_sync(self._article(1, body_size=64 * 1024))
                store.enqueue_article_for_sync(self._article(2))
                outbox = IngestionOutbox(store.database)

                batch = outbox.build_batch(
                    run_id="run",
                    batch_id="batch",
                    producer_version="test",
                    observed_at="2026-08-20",
                    max_payload_bytes=16 * 1024,
                )

                self.assertIsNotNone(batch)
                self.assertEqual(len(batch.items), 1)
                self.assertEqual(batch.items[0].canonical_url, "https://example.edu/news/2")
                with store.database.session_factory() as session:
                    rows = {
                        row.entity_key: row for row in session.scalars(select(SyncOutbox)).all()
                    }
                    poison = rows["source:https://example.edu/news/1"]
                    self.assertEqual(poison.status, "failed")
                    self.assertEqual(poison.last_error, "event_too_large")
                    self.assertIsNone(poison.batch_id)
                    healthy = rows["source:https://example.edu/news/2"]
                    self.assertEqual(healthy.status, "batched")
                    self.assertEqual(healthy.batch_id, "batch")

                # The poison event must not wedge later runs: nothing pending.
                self.assertIsNone(
                    outbox.build_batch(
                        run_id="run",
                        batch_id="batch-2",
                        producer_version="test",
                        observed_at="2026-08-20",
                        max_payload_bytes=16 * 1024,
                    )
                )
            finally:
                store.close()

    def test_all_oversized_events_fail_without_blocking_the_queue(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            store = self._store(root)
            try:
                store.enqueue_article_for_sync(self._article(1, body_size=64 * 1024))
                store.enqueue_article_for_sync(self._article(2, body_size=64 * 1024))
                outbox = IngestionOutbox(store.database)

                batch = outbox.build_batch(
                    run_id="run",
                    batch_id="batch",
                    producer_version="test",
                    observed_at="2026-08-20",
                    max_payload_bytes=16 * 1024,
                )

                self.assertIsNone(batch)
                with store.database.session_factory() as session:
                    rows = session.scalars(select(SyncOutbox)).all()
                    self.assertEqual({row.status for row in rows}, {"failed"})
                    self.assertEqual({row.last_error for row in rows}, {"event_too_large"})
            finally:
                store.close()


class InvalidEventTests(SyncHardeningTestCase):
    @staticmethod
    def _invalidate(store: Store, number: int, *, kind: str = "missing_field") -> tuple[str, str]:
        with store.database.session_factory.begin() as session:
            row = session.scalar(
                select(SyncOutbox).where(
                    SyncOutbox.entity_key == f"source:https://example.edu/news/{number}"
                )
            )
            payload = json.loads(row.payload_json)
            if kind == "missing_field":
                del payload["imageSources"]
            elif kind == "revision":
                payload["revisionHash"] = "f" * 64
            elif kind == "source":
                row.source_json = "{}"
            elif kind == "source_id":
                source = json.loads(row.source_json)
                source["id"] = "different-source"
                row.source_json = json.dumps(source)
            row.payload_json = json.dumps(payload) if kind != "json" else "{invalid"
            row.payload_sha256 = hashlib.sha256(row.payload_json.encode()).hexdigest()
            if kind == "digest":
                row.payload_sha256 = "0" * 64
            row.created_at = f"2030-01-01T00:00:{number:02}+00:00"
            return row.payload_json, row.payload_sha256

    def test_invalid_event_does_not_block_healthy_delivery_or_mutate_payload(self) -> None:
        for kind in ("missing_field", "json", "revision", "source", "source_id", "digest"):
            with self.subTest(kind=kind), TemporaryDirectory() as temp:
                store = self._store(Path(temp))
                try:
                    for number in (1, 2):
                        store.enqueue_article_for_sync(self._article(number))
                    payload, digest = self._invalidate(store, 1, kind=kind)
                    outbox = IngestionOutbox(store.database)
                    batch = outbox.build_batch(
                        run_id="run",
                        batch_id="batch",
                        producer_version="test",
                        observed_at="2026-10-08",
                        limit=1,
                    )
                    self.assertEqual(
                        [item.canonical_url for item in batch.items], ["https://example.edu/news/2"]
                    )
                    with store.database.session_factory() as session:
                        bad = session.scalar(
                            select(SyncOutbox).where(
                                SyncOutbox.entity_key == "source:https://example.edu/news/1"
                            )
                        )
                        self.assertEqual(bad.status, "failed")
                        self.assertEqual(bad.last_error, "invalid_event")
                        self.assertIsNone(bad.batch_id)
                        self.assertEqual((bad.payload_json, bad.payload_sha256), (payload, digest))
                    self.assertEqual(outbox.failed_event_count(), 1)
                finally:
                    store.close()

    def test_full_invalid_pages_continue_and_run_reports_only_new_event_failures(self) -> None:
        with TemporaryDirectory() as temp:
            store = self._store(Path(temp))
            try:
                for number in range(6):
                    store.enqueue_article_for_sync(self._article(number))
                    if number:
                        self._invalidate(store, number)
                sync = IngestionSyncClient(
                    store.database, store.data_dir, self.server, self.ingestion_secret
                )
                delivered = []

                def deliver(batch, _options, _object_executor):
                    delivered.extend(item.canonical_url for item in batch.items)
                    sync.outbox.mark_batch(batch.batch_id, status="acked")
                    return DeliveryResult("acked", len(batch.items), 0)

                sync._deliver = deliver
                try:
                    summary = sync.sync(options=SyncOptions(batch_size=2))
                    self.assertEqual(delivered, ["https://example.edu/news/0"])
                    self.assertEqual(summary["acked"], 1)
                    self.assertEqual(summary["failed_events"], 5)
                    self.assertEqual(summary["failed"], 0)
                    self.assertEqual(summary["health"], "degraded")
                    self.assertEqual(cli._failure_exit_code(summary), 2)
                    with store.database.session_factory() as session:
                        self.assertEqual(session.get(SyncRun, summary["runId"]).errors, 5)
                    later_summary = sync.sync()
                    self.assertEqual(later_summary["failed_events"], 0)
                    self.assertEqual(later_summary["failed_backlog"], 5)
                    self.assertEqual(later_summary["health"], "healthy")
                finally:
                    sync.close()
            finally:
                store.close()

    def test_source_descriptor_revisions_are_delivered_in_separate_batches(self) -> None:
        with TemporaryDirectory() as temp:
            store = self._store(Path(temp))
            try:
                for number in (1, 2):
                    store.enqueue_article_for_sync(self._article(number))
                with store.database.session_factory.begin() as session:
                    row = session.scalar(
                        select(SyncOutbox).where(
                            SyncOutbox.entity_key == "source:https://example.edu/news/1"
                        )
                    )
                    source = json.loads(row.source_json)
                    source["name"] = "Previous source name"
                    row.source_json = json.dumps(source)
                outbox = IngestionOutbox(store.database)
                batches = [
                    outbox.build_batch(
                        run_id="run",
                        batch_id=f"batch-{i}",
                        producer_version="test",
                        observed_at="2026-10-08",
                    )
                    for i in (1, 2)
                ]
                self.assertEqual([len(batch.items) for batch in batches], [1, 1])
                self.assertEqual(
                    {item.canonical_url for batch in batches for item in batch.items},
                    {self._article(i).url for i in (1, 2)},
                )
                self.assertEqual(outbox.failed_event_count(), 0)
            finally:
                store.close()

    def test_invalid_batch_arguments_do_not_retire_events(self) -> None:
        with TemporaryDirectory() as temp:
            store = self._store(Path(temp))
            try:
                store.enqueue_article_for_sync(self._article(1))
                outbox = IngestionOutbox(store.database)
                with self.assertRaises(ValueError):
                    outbox.build_batch(
                        run_id="run",
                        batch_id="batch",
                        producer_version="",
                        observed_at="2026-10-08",
                    )
                with store.database.session_factory() as session:
                    self.assertEqual(session.scalar(select(SyncOutbox)).status, "pending")
            finally:
                store.close()

    def test_archive_rebuild_replaces_obsolete_payload_without_local_files(self) -> None:
        import shutil

        from ustc_crawler.markdown import image_source_hash, local_image_url

        with TemporaryDirectory() as temp:
            store = self._store(Path(temp))
            try:
                article = self._article(1)
                article.body_html = "<p>Restored<img src='/image.png' alt='Image'></p>"
                store.save_article_and_enqueue_for_sync(article)
                self._invalidate(store, 1)
                with store.database.session_factory.begin() as session:
                    old = session.scalar(select(SyncOutbox))
                    old.event_id = "obsolete-event"
                    old.revision_hash = "a" * 64
                    old.created_at = "2026-09-01T00:00:00+00:00"
                    payload = json.loads(old.payload_json)
                    payload["revisionHash"] = old.revision_hash
                    old.payload_json = json.dumps(payload)
                    old.payload_sha256 = hashlib.sha256(old.payload_json.encode()).hexdigest()
                    old_payload = old.payload_json
                shutil.rmtree(store.data_dir / "articles")
                shutil.rmtree(store.data_dir / "sync-objects")
                progress = []
                result = store.rebuild_markdown(chunk_size=1, progress=progress.append)
                self.assertEqual(result["errors"], 0)
                self.assertEqual(result["enqueued"], 1)
                self.assertEqual(progress, [result])
                outbox = IngestionOutbox(store.database)
                batch = outbox.build_batch(
                    run_id="run",
                    batch_id="batch",
                    producer_version="test",
                    observed_at="2026-10-08",
                )
                self.assertEqual(len(batch.items), 1)
                source = "https://example.edu/image.png"
                self.assertEqual(batch.items[0].image_sources, {image_source_hash(source): source})
                markdown = next(
                    item
                    for item in outbox.batch_objects(batch.batch_id)
                    if item.kind == "body_markdown"
                )
                self.assertIn(local_image_url(source), Path(markdown.local_path).read_text())
                with store.database.session_factory() as session:
                    old = session.get(SyncOutbox, "obsolete-event")
                    self.assertEqual(old.status, "superseded")
                    self.assertEqual(old.payload_json, old_payload)
            finally:
                store.close()

    def test_rebuild_keeps_identical_bundle_files_and_repairs_corruption(self) -> None:
        with TemporaryDirectory() as temp, closing(self._store(Path(temp))) as store:
            article = self._article(1)
            store.save_article(article)
            bundle = article_bundle_path(store.data_dir, article.url)
            html = bundle.with_suffix(".html")
            os.utime(html, (1, 1))
            self.assertEqual(store.rebuild_markdown()["changed"], 1)
            self.assertEqual(html.stat().st_mtime, 1)

            expected = bundle.read_bytes()
            os.utime(bundle, (1, 1))
            self.assertEqual(store.rebuild_markdown()["changed"], 0)
            self.assertEqual(bundle.stat().st_mtime, 1)
            self.assertEqual(html.stat().st_mtime, 1)

            # A same-size corrupt file and a link to correct bytes both need repair.
            bundle.write_bytes(b"x" * len(expected))
            original = html.rename(Path(temp) / "original.html")
            html.symlink_to(original)
            self.assertEqual(store.rebuild_markdown()["errors"], 0)
            self.assertEqual(bundle.read_bytes(), expected)
            self.assertFalse(html.is_symlink())
            self.assertEqual(html.read_bytes(), article.body_html.encode())
            self.assertEqual(original.read_bytes(), html.read_bytes())

            alias = Path(temp) / "linked.json"
            alias.hardlink_to(bundle)
            self.assertEqual(store.rebuild_markdown()["errors"], 0)
            self.assertFalse(bundle.samefile(alias))
            self.assertEqual(alias.read_bytes(), expected)

    def test_rebuild_reuses_page_attachments_and_refreshes_source_policy(self) -> None:
        with TemporaryDirectory() as temp, closing(self._store(Path(temp))) as store:
            first = self._article(1)
            first.source_page_url = "https://example.edu/original/1"
            store.save_article(first)
            for number in range(2, 7):
                store.save_article(self._article(number))
            for index, url in enumerate((first.url, first.source_page_url)):
                store.save_asset(
                    url=f"https://example.edu/files/{index}.pdf",
                    source_url=url,
                    body=f"attachment {index}".encode(),
                    mime_type="application/pdf",
                )

            reads = {"assets": 0, "sources": 0}

            def count_reads(_conn, _cursor, statement, *_args):
                for table in reads:
                    if f"FROM {table}" in statement:
                        reads[table] += 1

            def update_source(progress):
                if progress["scanned"] == 3:
                    source = self._source()
                    source.discovery_only = True
                    store.add_source(source)

            event.listen(store.database.engine, "before_cursor_execute", count_reads)
            try:
                result = store.rebuild_markdown(chunk_size=3, progress=update_source)
            finally:
                event.remove(store.database.engine, "before_cursor_execute", count_reads)

            self.assertEqual(result["changed"], 6)
            self.assertEqual(result["enqueued"], 3)
            self.assertEqual(result["errors"], 0)
            self.assertEqual(reads, {"assets": 2, "sources": 2})
            with store.database.session_factory() as session:
                payloads = [
                    json.loads(row.payload_json) for row in session.scalars(select(SyncOutbox))
                ]
            self.assertEqual(
                {
                    item["canonicalUrl"]: [
                        obj["sourceUrl"] for obj in item["objects"] if obj["kind"] == "asset"
                    ]
                    for item in payloads
                },
                {
                    first.url: [
                        "https://example.edu/files/0.pdf",
                        "https://example.edu/files/1.pdf",
                    ],
                    self._article(2).url: [],
                    self._article(3).url: [],
                },
            )

    def test_rebuild_reports_error_location_and_continues(self) -> None:
        from unittest.mock import patch

        with TemporaryDirectory() as temp:
            store = self._store(Path(temp))
            try:
                for number in (1, 2):
                    store.save_article_and_enqueue_for_sync(self._article(number))
                progress = []
                with patch.object(
                    store, "write_article_bundle", side_effect=[ValueError("private body"), None]
                ):
                    result = store.rebuild_markdown(progress=progress.append)
                self.assertEqual(result["scanned"], 2)
                self.assertEqual(result["errors"], 1)
                self.assertEqual(
                    progress,
                    [
                        {"url": "https://example.edu/news/1", "error": "ValueError"},
                        result,
                    ],
                )
            finally:
                store.close()


class ReplayIsolationTests(SyncHardeningTestCase):
    def test_unrebuildable_replay_batch_is_failed_and_does_not_wedge(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise AssertionError(f"no server request expected: {request.url}")

        with TemporaryDirectory() as temp:
            root = Path(temp)
            store = self._store(root)
            client = httpx.Client(transport=httpx.MockTransport(handler))
            try:
                # Legacy batch above the 100-item protocol limit: replaying it
                # raises a pydantic ValidationError during rebuild.
                self._insert_batch(
                    store,
                    "legacy-oversized",
                    count=101,
                    batch_status="pending",
                    item_status="pending",
                    outbox_status="batched",
                )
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
                self.assertEqual(summary["status"], "completed")
                with store.database.session_factory() as session:
                    batch = session.get(SyncBatch, "legacy-oversized")
                    self.assertEqual(batch.status, "failed")
                    self.assertEqual(batch.last_error, "batch_rebuild_error")

                # The failed batch is terminal: the next run neither replays
                # it nor raises.
                sync = IngestionSyncClient(
                    store.database,
                    store.data_dir,
                    self.server,
                    self.ingestion_secret,
                    http_client=client,
                )
                try:
                    resumed = sync.sync()
                finally:
                    sync.close()
                self.assertEqual(resumed["batches"], 0)
                self.assertEqual(resumed["status"], "completed")
            finally:
                store.close()


class RecoverOversizedCliTests(SyncHardeningTestCase):
    def test_cli_exposes_sync_recover_oversized(self) -> None:
        parser = build_parser()
        args = parser.parse_args(
            ["sync-recover-oversized", "--db", "db.sqlite", "batch-1"],
        )
        self.assertEqual(args.command, "sync-recover-oversized")
        self.assertEqual(args.batch_id, "batch-1")

    def test_cli_sync_recover_oversized_releases_batch_events(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            store = self._store(root)
            try:
                self._insert_batch(
                    store,
                    "oversized",
                    count=101,
                    batch_status="failed",
                    item_status="failed",
                    outbox_status="failed",
                )
            finally:
                store.close()

            exit_code = main(
                [
                    "sync-recover-oversized",
                    "--db",
                    str(root / "crawler.sqlite"),
                    "--data-dir",
                    str(root / "data"),
                    "oversized",
                ]
            )

            self.assertEqual(exit_code, 0)
            store = Store(root / "crawler.sqlite", root / "data")
            try:
                with store.database.session_factory() as session:
                    batch = session.get(SyncBatch, "oversized")
                    self.assertEqual(batch.status, "superseded")
                    rows = session.scalars(select(SyncOutbox)).all()
                    self.assertEqual({row.status for row in rows}, {"pending"})
            finally:
                store.close()


class ArchivedObjectBytesTests(SyncHardeningTestCase):
    def _archive_batch(self, store: Store, owner: int, *numbers: int) -> tuple[str, BatchObject]:
        item_key = store.enqueue_article_for_sync(self._article(owner))
        assert item_key is not None
        for number in numbers:
            store.enqueue_article_for_sync(self._article(number))
        outbox = IngestionOutbox(store.database)
        batch = outbox.build_batch(
            run_id="archive-run",
            batch_id="archive-batch",
            producer_version="test",
            observed_at="2026-10-08T00:00:00+08:00",
        )
        self.assertIsNotNone(batch)
        entry = next(
            entry
            for entry in outbox.batch_object_entries(batch.batch_id, item_keys={item_key})
            if entry.manifest.kind == "body_html"
        )
        Path(entry.manifest.local_path).unlink()
        return batch.batch_id, entry

    def test_archive_lookup_reads_only_indexed_batch_articles(self) -> None:
        from unittest.mock import patch

        from ustc_crawler.models import sanitize_text

        with TemporaryDirectory() as temp:
            store = self._store(Path(temp))
            try:
                # Same-sized unrelated bodies would all pass the old length
                # filter. Recovery must not inspect them to find the batch body.
                for number in range(100, 300):
                    store.save_article(self._article(number))
                store.save_article(self._article(999))
                batch_id, entry = self._archive_batch(store, 999)
                sync = IngestionSyncClient(
                    store.database,
                    store.data_dir,
                    self.server,
                    self.ingestion_secret,
                )
                statements: list[tuple[str, object]] = []

                def record_query(
                    _connection, _cursor, statement, parameters, _context, _executemany
                ):
                    if statement.lstrip().upper().startswith("SELECT"):
                        statements.append((statement, parameters))

                event.listen(store.database.engine, "before_cursor_execute", record_query)
                try:
                    with patch(
                        "ustc_crawler.models.sanitize_text", wraps=sanitize_text
                    ) as sanitize:
                        body = sync._object_bytes(entry, batch_id=batch_id)
                    self.assertEqual(body, self._article(999).body_html.encode())
                    self.assertEqual(sanitize.call_count, 1)
                    self.assertEqual(sanitize.call_args.args, (self._article(999).body_html,))
                finally:
                    event.remove(store.database.engine, "before_cursor_execute", record_query)
                    sync.close()
                self.assertEqual(len(statements), 1)
                with store.database.engine.connect() as connection:
                    plans = connection.exec_driver_sql(
                        "EXPLAIN QUERY PLAN " + statements[0][0],
                        statements[0][1],
                    ).all()
                details = [row[3] for row in plans]
                self.assertTrue(
                    any("SEARCH sync_batch_items USING INDEX" in detail for detail in details)
                )
                self.assertTrue(any("SEARCH articles USING INDEX" in detail for detail in details))
                self.assertFalse(
                    any("SCAN" in detail or "TEMP B-TREE" in detail for detail in details)
                )
            finally:
                store.close()

    def test_archive_lookup_rejects_changed_size_digest_and_missing_batch(self) -> None:
        with TemporaryDirectory() as temp:
            store = self._store(Path(temp))
            try:
                store.save_article(self._article(1))
                batch_id, entry = self._archive_batch(store, 1)
                sync = IngestionSyncClient(
                    store.database,
                    store.data_dir,
                    self.server,
                    self.ingestion_secret,
                )
                try:
                    manifest = entry.manifest
                    for invalid in (
                        manifest.model_copy(update={"size": manifest.size + 10}),
                        manifest.model_copy(update={"sha256": "0" * 64}),
                    ):
                        with self.subTest(manifest=invalid.kind):
                            with self.assertRaises(ImmutableObjectChangedError):
                                sync._archived_object_bytes(
                                    BatchObject(entry.item_key, invalid), batch_id=batch_id
                                )
                    with self.assertRaises(ImmutableObjectChangedError):
                        sync._archived_object_bytes(entry, batch_id="missing-batch")
                finally:
                    sync.close()
            finally:
                store.close()

    def test_archive_lookup_requires_a_matching_body_in_this_batch(self) -> None:
        for separate in (False, True):
            with (
                self.subTest(separate=separate),
                TemporaryDirectory() as temp,
                closing(self._store(Path(temp))) as store,
                (
                    closing(self._store(Path(temp) / "archive")) if separate else nullcontext(store)
                ) as archive,
            ):
                batch_id, entry = self._archive_batch(store, 1, 2)
                original = self._article(1).body_html
                unrelated = self._article(3)
                unrelated.body_html = original
                archive.save_article(unrelated)
                sync = IngestionSyncClient(
                    store.database,
                    store.data_dir,
                    self.server,
                    self.ingestion_secret,
                    archive_database=archive.database,
                )
                with closing(sync):
                    # Exact bytes outside this batch cannot replace a missing owner.
                    with self.assertRaises(ImmutableObjectChangedError):
                        sync._object_bytes(entry, batch_id=batch_id)

                    shared = self._article(2)
                    shared.body_html = original
                    archive.save_article(shared)
                    self.assertEqual(
                        sync._object_bytes(entry, batch_id=batch_id), original.encode()
                    )

                    changed = self._article(1)
                    changed.body_html = "<p>Changed after the immutable event</p>"
                    archive.save_article(changed)
                    self.assertEqual(
                        sync._object_bytes(entry, batch_id=batch_id), original.encode()
                    )
                    archive.save_article(self._article(2))
                    with self.assertRaises(ImmutableObjectChangedError):
                        sync._object_bytes(entry, batch_id=batch_id)


class AttemptsAndRequeueTests(SyncHardeningTestCase):
    def test_mark_batch_error_increments_attempts(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            store = self._store(root)
            try:
                store.enqueue_article_for_sync(self._article(1))
                outbox = IngestionOutbox(store.database)
                batch = outbox.build_batch(
                    run_id="run",
                    batch_id="batch",
                    producer_version="test",
                    observed_at="2026-08-20",
                )
                self.assertIsNotNone(batch)

                outbox.mark_batch_error("batch", "network_error")
                outbox.mark_batch_error("batch", "network_error")

                with store.database.session_factory() as session:
                    persisted = session.get(SyncBatch, "batch")
                    self.assertEqual(persisted.attempts, 2)
                    self.assertEqual(persisted.last_error, "network_error")
            finally:
                store.close()

    def test_requeue_failed_batches_honors_attempt_threshold_unless_forced(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            store = self._store(root)
            try:
                self._insert_batch(
                    store,
                    "exhausted",
                    count=3,
                    batch_status="failed",
                    item_status="failed",
                    outbox_status="failed",
                    last_error="immutable_object_changed",
                    attempts=5,
                )
                outbox = IngestionOutbox(store.database)

                result = outbox.requeue_failed_batches(errors={"immutable_object_changed"})
                self.assertEqual(result, {"batches": 0, "events": 0, "skipped": 0})
                with store.database.session_factory() as session:
                    batch = session.get(SyncBatch, "exhausted")
                    self.assertEqual(batch.status, "failed")
                    rows = session.scalars(select(SyncOutbox)).all()
                    self.assertEqual({row.status for row in rows}, {"failed"})

                forced = outbox.requeue_failed_batches(
                    errors={"immutable_object_changed"},
                    force=True,
                )
                self.assertEqual(forced, {"batches": 1, "events": 3, "skipped": 0})
                with store.database.session_factory() as session:
                    batch = session.get(SyncBatch, "exhausted")
                    self.assertEqual(batch.status, "superseded")
                    rows = session.scalars(select(SyncOutbox)).all()
                    self.assertEqual({row.status for row in rows}, {"pending"})
            finally:
                store.close()

    def test_requeue_failed_batches_still_releases_batches_below_threshold(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            store = self._store(root)
            try:
                self._insert_batch(
                    store,
                    "recoverable",
                    count=2,
                    batch_status="failed",
                    item_status="failed",
                    outbox_status="failed",
                    last_error="immutable_object_changed",
                    attempts=4,
                )
                outbox = IngestionOutbox(store.database)
                result = outbox.requeue_failed_batches(errors={"immutable_object_changed"})
                self.assertEqual(result, {"batches": 1, "events": 2, "skipped": 0})
            finally:
                store.close()

    def test_cli_sync_requeue_failed_force_flag(self) -> None:
        parser = build_parser()
        args = parser.parse_args(["sync-requeue-failed"])
        self.assertFalse(args.force)
        args = parser.parse_args(["sync-requeue-failed", "--force"])
        self.assertTrue(args.force)


class MarkBatchVocabularyTests(SyncHardeningTestCase):
    def test_mark_batch_rejects_unknown_status(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            store = self._store(root)
            try:
                store.enqueue_article_for_sync(self._article(1))
                outbox = IngestionOutbox(store.database)
                batch = outbox.build_batch(
                    run_id="run",
                    batch_id="batch",
                    producer_version="test",
                    observed_at="2026-08-20",
                )
                self.assertIsNotNone(batch)

                with self.assertRaisesRegex(ValueError, "unknown batch status"):
                    outbox.mark_batch("batch", status="bogus")

                with store.database.session_factory() as session:
                    persisted = session.get(SyncBatch, "batch")
                    self.assertEqual(persisted.status, "pending")

                for status in ("pending", "uploading", "acked", "partial", "failed", "superseded"):
                    outbox.mark_batch("batch", status=status)
                    with store.database.session_factory() as session:
                        self.assertEqual(session.get(SyncBatch, "batch").status, status)
            finally:
                store.close()


class SigtermTests(SyncHardeningTestCase):
    def test_sigterm_drains_inflight_batches_and_finishes_run(self) -> None:
        import signal

        with TemporaryDirectory() as temp:
            root = Path(temp)
            store = self._store(root)
            try:
                for number in range(3):
                    store.enqueue_article_for_sync(self._article(number))
                sync = IngestionSyncClient(
                    store.database,
                    store.data_dir,
                    self.server,
                    self.ingestion_secret,
                )
                delivered: list[str] = []

                def deliver(batch, _options, _object_executor):
                    delivered.append(batch.batch_id)
                    if len(delivered) == 1:
                        os.kill(os.getpid(), signal.SIGTERM)
                    sync.outbox.mark_batch(batch.batch_id, status="acked")
                    return DeliveryResult("acked", len(batch.items), 0)

                sync._deliver = deliver
                before = signal.getsignal(signal.SIGTERM)
                try:
                    summary = sync.sync(options=SyncOptions(batch_size=1))
                finally:
                    sync.close()

                # The in-flight batch drained and was acked; no new batches
                # were claimed after the signal.
                self.assertEqual(summary["status"], "partial")
                self.assertEqual(summary["acked"], 1)
                self.assertEqual(summary["batches"], 1)
                with store.database.session_factory() as session:
                    rows = session.scalars(select(SyncOutbox)).all()
                    self.assertEqual(
                        sum(row.status == "pending" for row in rows),
                        2,
                    )
                    run = session.scalar(select(SyncRun))
                    self.assertEqual(run.status, "partial")
                    self.assertIsNotNone(run.finished_at)

                # The previous disposition is restored after the run.
                self.assertEqual(signal.getsignal(signal.SIGTERM), before)
            finally:
                store.close()

    def test_rebuild_cli_sigterm_closes_database_and_preserves_completed_work(self) -> None:
        import signal
        import unittest.mock

        with TemporaryDirectory() as temp:
            root = Path(temp)
            store = self._store(root)
            for number in (1, 2):
                store.save_article(self._article(number))
            store.close()
            original = IngestionOutbox.enqueue_article_with_status

            def enqueue_and_interrupt(outbox, article, data_dir, **kwargs):
                result = original(outbox, article, data_dir, **kwargs)
                os.kill(os.getpid(), signal.SIGTERM)
                return result

            before = signal.getsignal(signal.SIGTERM)
            with unittest.mock.patch.object(
                IngestionOutbox, "enqueue_article_with_status", enqueue_and_interrupt
            ):
                code = main(
                    [
                        "rebuild-markdown",
                        "--db",
                        str(root / "crawler.sqlite"),
                        "--data-dir",
                        str(root / "data"),
                    ]
                )
            self.assertEqual(code, 130)
            self.assertEqual(signal.getsignal(signal.SIGTERM), before)
            store = self._store(root)
            try:
                with store.database.session_factory() as session:
                    self.assertEqual(len(session.scalars(select(SyncOutbox)).all()), 1)
                resumed = store.rebuild_markdown()
                self.assertEqual(resumed["errors"], 0)
                self.assertEqual(resumed["enqueued"], 1)
                with store.database.session_factory() as session:
                    self.assertEqual(len(session.scalars(select(SyncOutbox)).all()), 2)
            finally:
                store.close()

    def test_cli_sigterm_wrapper_raises_keyboard_interrupt(self) -> None:
        import signal

        previous = signal.signal(signal.SIGTERM, signal.SIG_DFL)
        try:
            with self.assertRaises(KeyboardInterrupt):
                with _sigterm_as_keyboard_interrupt():
                    os.kill(os.getpid(), signal.SIGTERM)
                    time.sleep(0.1)
            # The wrapper restores the previous handler.
            self.assertIs(signal.getsignal(signal.SIGTERM), previous)
        finally:
            signal.signal(signal.SIGTERM, previous)


class ProgressLogTests(SyncHardeningTestCase):
    def test_each_batch_writes_one_progress_line_to_stderr(self) -> None:
        import contextlib
        import io

        with TemporaryDirectory() as temp:
            root = Path(temp)
            store = self._store(root)
            try:
                for number in range(2):
                    store.enqueue_article_for_sync(self._article(number))
                sync = IngestionSyncClient(
                    store.database,
                    store.data_dir,
                    self.server,
                    self.ingestion_secret,
                )
                batch_ids: list[str] = []

                def deliver(batch, _options, _object_executor):
                    batch_ids.append(batch.batch_id)
                    sync.outbox.mark_batch(batch.batch_id, status="acked")
                    return DeliveryResult("acked", len(batch.items), 0)

                sync._deliver = deliver
                captured = io.StringIO()
                try:
                    with contextlib.redirect_stderr(captured):
                        sync.sync(options=SyncOptions(batch_size=1))
                finally:
                    sync.close()

                lines = [line for line in captured.getvalue().splitlines() if "sync batch" in line]
                self.assertEqual(len(lines), 2)
                for batch_id, line in zip(batch_ids, lines, strict=True):
                    self.assertIn(batch_id, line)
                self.assertIn("acked=1", lines[0])
                self.assertIn("acked=2", lines[1])
                self.assertIn("failed=0", lines[1])
            finally:
                store.close()


class ObjectReadTests(SyncHardeningTestCase):
    def test_upload_reuses_prechecked_object_bytes(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/ingestion/publications/batches":
                return httpx.Response(200, json=self._batch_response(request), request=request)
            if request.url.path == "/api/ingestion/publications/objects/plan":
                return httpx.Response(
                    200, json=self._plan_response(request, upload=True), request=request
                )
            if request.url.path.startswith("/api/ingestion/publications/objects/"):
                return httpx.Response(200, json=self._upload_response(request), request=request)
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
                reads = 0
                original = sync._object_bytes

                def counted(entry, *, batch_id):
                    nonlocal reads
                    reads += 1
                    return original(entry, batch_id=batch_id)

                sync._object_bytes = counted
                try:
                    summary = sync.sync()
                finally:
                    sync.close()
                self.assertEqual(summary["acked"], 1)
                # body_html + body_markdown, each read exactly once (the
                # precheck hands its bytes to the upload instead of the
                # upload re-reading the spool).
                self.assertEqual(reads, 2)
            finally:
                store.close()

    @staticmethod
    def _batch_response(request: httpx.Request) -> dict:
        payload = json.loads(request.content)
        return {
            "batchId": payload["batchId"],
            "clientRunId": payload["clientRunId"],
            "payloadDigest": hashlib.sha256(request.content).hexdigest(),
            "results": [
                {
                    "sourceId": item["sourceId"],
                    "canonicalUrl": item["canonicalUrl"],
                    "revisionHash": item["revisionHash"],
                    "status": "created",
                    "publicationId": "publication-id",
                    "revisionId": "revision-id",
                }
                for item in payload["items"]
            ],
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


class HttpErrorClassificationTests(SyncHardeningTestCase):
    def test_programming_httpx_errors_raise_without_retry(self) -> None:
        calls = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            raise httpx.LocalProtocolError("client misuse", request=request)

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
                    sleep=lambda _seconds: None,
                )
                try:
                    with self.assertRaises(httpx.LocalProtocolError):
                        sync.sync(options=SyncOptions(max_retries=3))
                finally:
                    sync.close()
                self.assertEqual(calls, 1)
            finally:
                store.close()

    def test_redirect_response_fails_batch_terminally(self) -> None:
        calls = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            return httpx.Response(
                302,
                headers={"Location": "https://evil.example.test/"},
                request=request,
            )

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
                    summary = sync.sync(options=SyncOptions(max_retries=3))
                finally:
                    sync.close()
                self.assertEqual(summary["failed"], 1)
                self.assertEqual(summary["status"], "completed")
                self.assertEqual(calls, 1)
                with store.database.session_factory() as session:
                    batch = session.scalar(select(SyncBatch))
                    self.assertEqual(batch.status, "failed")
                    self.assertEqual(batch.last_error, "http_redirect")
                    self.assertIsNone(batch.response_json)
            finally:
                store.close()

    def test_retry_after_http_date_is_interpreted_as_gmt(self) -> None:
        import time as time_module

        from ustc_crawler.sync.client import _retry_after

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                429,
                headers={"Retry-After": "Wed, 01 Jan 2030 00:00:10 -0000"},
                request=request,
            )

        request = httpx.Request("GET", "https://ingest.example.test/")
        transport = httpx.MockTransport(handler)
        response = transport.handle_request(request)
        now = datetime(2030, 1, 1, 0, 0, 0, tzinfo=UTC).timestamp()
        previous_tz = os.environ.get("TZ")
        os.environ["TZ"] = "America/New_York"
        time_module.tzset()
        try:
            self.assertEqual(_retry_after(response, lambda: now), 10.0)
        finally:
            if previous_tz is None:
                del os.environ["TZ"]
            else:
                os.environ["TZ"] = previous_tz
            time_module.tzset()


class ExitCodeTests(SyncHardeningTestCase):
    def test_sync_exit_code_reflects_failed_batches(self) -> None:
        import unittest.mock

        class FakeClient:
            summary: dict = {}

            def __init__(self, *_args, **_kwargs) -> None:
                pass

            def sync(self, **_kwargs) -> dict:
                return dict(self.summary)

            def close(self) -> None:
                pass

        with TemporaryDirectory() as temp:
            root = Path(temp)
            argv = [
                "sync",
                "--server",
                self.server,
                "--db",
                str(root / "crawler.sqlite"),
                "--data-dir",
                str(root / "data"),
            ]
            env = {"USTC_CRAWLER_INGESTION_SECRET": self.ingestion_secret}
            with (
                unittest.mock.patch.dict(os.environ, env),
                unittest.mock.patch.object(cli, "IngestionSyncClient", FakeClient),
            ):
                FakeClient.summary = {"failed": 0}
                self.assertEqual(main(argv), 0)
                for summary in (
                    {"failed": 2},
                    {"failed_events": 1},
                    {"pending": 1},
                    {"failed": 0, "pending": 0, "status": "partial"},
                ):
                    with self.subTest(summary=summary):
                        FakeClient.summary = summary
                        self.assertEqual(main(argv), 2)

    def test_sync_without_server_exits_cleanly_with_usage_error(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            with self.assertRaises(SystemExit) as raised:
                main(
                    [
                        "sync",
                        "--db",
                        str(root / "crawler.sqlite"),
                        "--data-dir",
                        str(root / "data"),
                    ]
                )
            self.assertEqual(raised.exception.code, 2)

    def test_crawl_exit_code_reflects_errors(self) -> None:
        import unittest.mock

        with unittest.mock.patch.object(cli, "run_crawl") as run_crawl:
            run_crawl.return_value = {"processed": 1, "errors": 0}
            self.assertEqual(main(["crawl"]), 0)
            run_crawl.return_value = {"processed": 1, "errors": 3}
            self.assertEqual(main(["crawl"]), 2)


class ErrorDetailPersistenceTests(SyncHardeningTestCase):
    def _run_sync(self, store: Store, handler) -> dict:
        client = httpx.Client(transport=httpx.MockTransport(handler))
        sync = IngestionSyncClient(
            store.database,
            store.data_dir,
            self.server,
            self.ingestion_secret,
            http_client=client,
        )
        try:
            return sync.sync()
        finally:
            sync.close()

    def test_4xx_persists_sanitized_response_excerpt(self) -> None:
        body = (
            '{"issues": ['
            '{"path": ["items", 0, "title"], "message": "Required"}, '
            '{"path": ["items", 0, "publishedAt"], "message": "Invalid date"}'
            "]}"
        )

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                400,
                content=body.encode("utf-8"),
                headers={"Content-Type": "application/json"},
                request=request,
            )

        with TemporaryDirectory() as temp:
            root = Path(temp)
            store = self._store(root)
            try:
                store.enqueue_article_for_sync(self._article(1))
                summary = self._run_sync(store, handler)

                self.assertEqual(summary["failed"], 1)
                with store.database.session_factory() as session:
                    batch = session.scalar(select(SyncBatch))
                    row = session.scalar(select(SyncOutbox))
                    self.assertEqual(batch.status, "failed")
                    self.assertEqual(batch.last_error, "http_400")
                    persisted = json.loads(batch.response_json)
                    self.assertEqual(persisted["error"], "http_400")
                    self.assertIn('"title"', persisted["detail"])
                    self.assertIn("Required", persisted["detail"])
                    self.assertIn("publishedAt", persisted["detail"])
                    # The event rows keep the error code only.
                    self.assertEqual(row.last_error, "http_400")
                    self.assertIsNone(row.response_json)
            finally:
                store.close()

    def test_excerpt_is_flattened_and_truncated(self) -> None:
        body = "  " + "verbose detail with\nnewlines\tand   spaces  " * 40

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                400,
                content=body.encode("utf-8"),
                headers={"Content-Type": "text/plain"},
                request=request,
            )

        with TemporaryDirectory() as temp:
            root = Path(temp)
            store = self._store(root)
            try:
                store.enqueue_article_for_sync(self._article(1))
                summary = self._run_sync(store, handler)

                self.assertEqual(summary["failed"], 1)
                with store.database.session_factory() as session:
                    batch = session.scalar(select(SyncBatch))
                    persisted = json.loads(batch.response_json)
                    detail = persisted["detail"]
                    self.assertLessEqual(len(detail), MAX_ERROR_DETAIL_CHARS)
                    self.assertGreater(len(detail), MAX_ERROR_DETAIL_CHARS - 10)
                    self.assertNotIn("\n", detail)
                    self.assertNotIn("\t", detail)
                    self.assertNotIn("  ", detail)
            finally:
                store.close()

    def test_excerpt_redacts_ingestion_secret(self) -> None:
        body = f"authentication failed for token {self.ingestion_secret} on account 42"

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                400,
                content=body.encode("utf-8"),
                headers={"Content-Type": "text/plain"},
                request=request,
            )

        with TemporaryDirectory() as temp:
            root = Path(temp)
            store = self._store(root)
            try:
                store.enqueue_article_for_sync(self._article(1))
                summary = self._run_sync(store, handler)

                self.assertEqual(summary["failed"], 1)
                with store.database.session_factory() as session:
                    batch = session.scalar(select(SyncBatch))
                    self.assertNotIn(self.ingestion_secret, batch.response_json)
                    persisted = json.loads(batch.response_json)
                    self.assertIn("[redacted]", persisted["detail"])
                    self.assertIn("authentication failed for token", persisted["detail"])
            finally:
                store.close()

    def test_empty_error_body_keeps_response_json_empty(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(400, content=b"", request=request)

        with TemporaryDirectory() as temp:
            root = Path(temp)
            store = self._store(root)
            try:
                store.enqueue_article_for_sync(self._article(1))
                summary = self._run_sync(store, handler)

                self.assertEqual(summary["failed"], 1)
                with store.database.session_factory() as session:
                    batch = session.scalar(select(SyncBatch))
                    self.assertEqual(batch.last_error, "http_400")
                    self.assertIsNone(batch.response_json)
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
