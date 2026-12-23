import json

from ustc_crawler.cli import build_parser
from ustc_crawler.crawl import CrawlOptions, run_crawl
from ustc_crawler.db.models import SyncBatch, SyncOutbox
from ustc_crawler.models import ArticleDocument
from ustc_crawler.sync.client import DeliveryResult, IngestionSyncClient, SyncOptions
from ustc_crawler.sync.models import MAX_INLINE_OBJECT_SIZE
from ustc_crawler.sync.outbox import IngestionOutbox

ROOT = "https://news.example.test/"
ARTICLE = ROOT + "notice.htm"
STAMP = "2026-12-23T00:00:00+00:00"


def _article(url=ARTICLE, attachments=(), title="课程选课安排"):
    html = "".join(f'<a href="{file}">附件</a>' for file in attachments)
    markdown = "\n".join(f"[附件]({file})" for file in attachments)
    return ArticleDocument(
        url=url,
        source_id="news",
        title=title,
        author="",
        published_at=STAMP,
        updated_at="",
        category="",
        summary="",
        body_html=html or "<p>通知</p>",
        body_markdown=markdown,
        body_text="课程选课时间和安排详见通知。",
        extraction_method="article",
        source_page_url=url,
    )


def _archive(store, url, size, header, *, refresh=False):
    source = store.data_dir / "download.pdf"
    with source.open("wb") as file:
        file.write(header)
        file.truncate(size)
    return store.save_asset_file(
        url=url,
        source_url=ARTICLE,
        body_path=source,
        mime_type="application/pdf",
        refresh_publications=refresh,
    )


def _build(outbox, name, *, limit=50):
    return outbox.build_batch(
        run_id="test", batch_id=name, producer_version="test", observed_at=STAMP, limit=limit
    )


def _ack(outbox, batch):
    identities = {(item.source_id, item.canonical_url, item.revision_hash) for item in batch.items}
    response = {
        "batchId": batch.batch_id,
        "clientRunId": batch.client_run_id,
        "payloadDigest": batch.payload_sha256(),
        "results": [
            {
                "sourceId": source,
                "canonicalUrl": url,
                "revisionHash": digest,
                "status": "created",
                "publicationId": url,
                "revisionId": digest,
            }
            for source, url, digest in sorted(identities)
        ],
    }
    return outbox.mark_batch_results(
        batch.batch_id,
        accepted_identities=identities,
        rejected_identities=(),
        response_json=json.dumps(response),
    )


def test_guard_keeps_exact_previous_original_and_origin_links(make_store):
    store = make_store()
    normal = ROOT + "boundary.pdf"
    retained = ROOT + "retained.pdf"
    deferred = ROOT + "deferred.pdf"
    size = MAX_INLINE_OBJECT_SIZE
    _archive(store, normal, size, b"%PDF-normal")
    _archive(store, retained, size + 1, b"%PDF-retained")
    existing = _article(attachments=(normal, retained))
    store.save_article_and_enqueue_for_sync(existing, document_urls={normal, retained})
    regular = IngestionOutbox(store.database)
    published = _build(regular, "published")
    assert [
        (obj.source_url, obj.size) for obj in published.items[0].objects if obj.kind == "asset"
    ] == [(normal, size), (retained, size + 1)]
    assert _ack(regular, published) == "acked"

    original_path = _archive(store, deferred, size + 1, b"%PDF-deferred")
    all_urls = {normal, retained, deferred}
    updated = _article(attachments=sorted(all_urls), title="课程选课安排补充通知")
    guard = IngestionOutbox(store.database, defer_new_large_attachments=True)
    store.save_article_and_enqueue_for_sync(updated, document_urls=all_urls, outbox=guard)
    batch = _build(guard, "guarded")
    item = batch.items[0]
    assert [(obj.source_url, obj.size) for obj in item.objects if obj.kind == "asset"] == [
        (normal, size),
        (retained, size + 1),
    ]
    assert not guard.batch_has_new_large_attachments(batch)
    assert guard.deferred_large_attachments == {(ARTICLE, deferred)}
    for obj in guard.batch_objects(batch.batch_id):
        if obj.kind in {"body_html", "body_markdown"}:
            assert deferred in (store.data_dir / obj.local_path).read_text()
    assert original_path is not None and original_path.stat().st_size == size + 1
    assert all_urls == store.asset_paths_for_article(ARTICLE).keys()

    # Even a same-size replacement of the archived URL needs a fresh receipt.
    _archive(store, retained, size + 1, b"%PDF-changed")
    manifest, _ = guard.spool_article(
        updated, store.data_dir, asset_paths=store.asset_paths_for_article(ARTICLE)
    )
    assert [obj.source_url for obj in manifest.objects if obj.kind == "asset"] == [normal]
    assert guard.deferred_large_attachments == {(ARTICLE, deferred), (ARTICLE, retained)}


def test_guard_counts_late_attachments_in_the_crawl_summary(
    make_store, make_source_config, monkeypatch
):
    source = make_source_config(seed_urls=[])
    store = make_store(source)
    small, large = ROOT + "small.pdf", ROOT + "large.pdf"
    article = _article(attachments=(small, large))
    store.save_article_and_enqueue_for_sync(article, document_urls={small, large})
    _archive(store, small, 64, b"%PDF-small", refresh=True)
    _archive(store, large, MAX_INLINE_OBJECT_SIZE + 1, b"%PDF-large", refresh=True)
    monkeypatch.setattr("ustc_crawler.crawl.load_config", lambda *args, **kwargs: ([source], ""))
    summary = run_crawl(
        CrawlOptions(
            db_path=str(store.db_path),
            data_dir=str(store.data_dir),
            incremental=True,
            defer_new_large_attachments=True,
        )
    )
    assert summary["attachment_updates"] == summary["deferred_large_attachments"] == 1
    assert summary["errors"] == 0
    assert not store.pending_article_assets("")
    batch = _build(IngestionOutbox(store.database), "late")
    assert [obj.source_url for obj in batch.items[0].objects if obj.kind == "asset"] == [small]


def test_guard_skips_immutable_batches_and_pending_events_then_allows_replay(
    make_store, monkeypatch
):
    store = make_store()
    outbox = IngestionOutbox(store.database)
    large = ROOT + "large.pdf"
    size = MAX_INLINE_OBJECT_SIZE + 1
    _archive(store, large, size, b"%PDF-large")
    existing = ROOT + "mixed.htm"
    mixed = _article(url=existing, attachments=(large,))
    store.save_article_and_enqueue_for_sync(mixed, document_urls={large})
    store.save_article_and_enqueue_for_sync(_article(url=ROOT + "mixed-small.htm"))
    held = _build(outbox, "held-mixed")
    assert len(held.items) == 2

    ordinary = ROOT + "ordinary.htm"
    store.save_article_and_enqueue_for_sync(_article(url=ordinary))
    pending = _article(attachments=(large,))
    store.save_article_and_enqueue_for_sync(pending, document_urls={large})
    client = IngestionSyncClient(
        store.database, store.data_dir, "https://api.example.test", "secret"
    )
    delivered = []

    def deliver(batch, options, executor):
        delivered.extend(item.canonical_url for item in batch.items)
        assert _ack(outbox, batch) == "acked"
        return DeliveryResult("acked", len(batch.items), 0)

    monkeypatch.setattr(client, "_deliver", deliver)
    try:
        result = client.sync(options=SyncOptions(batch_size=1, defer_new_large_attachments=True))
        assert delivered == [ordinary]
        assert result["status"] == "completed"
        assert result["deferred_large_attachment_batches"] == 1
        assert result["deferred_large_attachment_events"] == 1
        assert result["failed"] == result["pending"] == 0
        with store.database.session_factory() as session:
            assert session.get(SyncBatch, held.batch_id).attempts == 0
            original_event = outbox.event_id(held.items[0])
            assert session.get(SyncOutbox, original_event).status == "batched"
        assert _build(outbox, held.batch_id).payload_bytes() == held.payload_bytes()
        assert client.sync()["acked"] == 2
        assert set(delivered[1:]) == {ARTICLE, existing, ROOT + "mixed-small.htm"}
    finally:
        client.close()


def test_one_environment_switch_enables_both_commands(monkeypatch):
    env = "USTC_CRAWLER_DEFER_NEW_LARGE_ATTACHMENTS"
    monkeypatch.delenv(env, raising=False)
    for name in ("crawl", "sync"):
        assert not build_parser().parse_args([name]).defer_new_large_attachments
        assert (
            build_parser()
            .parse_args([name, "--defer-new-large-attachments"])
            .defer_new_large_attachments
        )
    monkeypatch.setenv(env, "1")
    for name in ("crawl", "sync"):
        assert build_parser().parse_args([name]).defer_new_large_attachments
