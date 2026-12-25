from __future__ import annotations

import json

from ustc_crawler.models import ArticleDocument, PageDocument


def _page(url: str, fetched_at: str, *, status: int = 200, error: str = "") -> PageDocument:
    return PageDocument(
        requested_url=url,
        final_url=url,
        status=status,
        content_type="text/html",
        fetched_at=fetched_at,
        title="",
        canonical_url="",
        html="<html></html>",
        links=[],
        images=[],
        error=error,
        page_kind="news_listing",
        access_mode="public" if status == 200 else "unavailable",
    )


def test_source_report_exposes_freshness_failures_and_delivery_denominator(
    make_store, make_source_config, tmp_path
):
    source = make_source_config(id="news")
    discovery = make_source_config(
        id="discover",
        name="Discovery",
        discovery_only=True,
        seed_urls=["https://discover.example.test/"],
    )
    store = make_store([source, discovery])
    article = ArticleDocument(
        url="https://news.example.test/2026/notice/1.htm",
        source_id="news",
        title="Latest notice",
        author="",
        published_at="2026-12-20",
        updated_at="",
        category="",
        summary="",
        body_html="<p>Notice</p>",
        body_text="Notice",
        body_markdown="Notice",
        extraction_method="test",
        source_page_url="https://news.example.test/notice/",
        publication_type="notice",
    )
    store.save_page(
        _page("https://news.example.test/notice/", "2026-12-22T01:00:00+08:00"), "news", 0
    )
    store.save_article(article)
    store.failure(article.url, "news", "TimeoutError", 0)
    store._core.execute(
        """INSERT INTO frontier(url,source_id,status,attempts,discovered_at,fetched_at)
           VALUES(?,?,?,?,?,?)""",
        (article.url, "news", "error", 1, "2026-12-22T01:00:00+08:00", "2026-12-22T02:00:00+08:00"),
    )
    store._core.commit()
    store._core.execute(
        """INSERT INTO sync_outbox(event_id,entity_key,revision_hash,payload_json,payload_sha256,
           object_manifest_json,status,attempts,source_json,created_at,updated_at)
           VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
        (
            "acked-event",
            f"news:{article.url}",
            "revision",
            "{}",
            "payload-hash",
            "[]",
            "acked",
            1,
            "{}",
            "2026-12-22T02:00:00+08:00",
            "2026-12-22T02:00:07+08:00",
        ),
    )
    store._core.execute(
        """INSERT INTO sync_outbox(event_id,entity_key,revision_hash,payload_json,payload_sha256,
           object_manifest_json,status,attempts,source_json,created_at,updated_at)
           VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
        (
            "acked-event-z",
            f"news:{article.url}",
            "revision-z",
            "{}",
            "payload-hash-z",
            "[]",
            "acked",
            1,
            "{}",
            "2026-12-22T01:59:50+08:00",
            "2026-12-22T02:00:07+08:00",
        ),
    )
    store._core.execute(
        """INSERT INTO sync_outbox(event_id,entity_key,revision_hash,payload_json,payload_sha256,
           object_manifest_json,status,attempts,source_json,created_at,updated_at)
           VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
        (
            "pending-event",
            f"news:{article.url}",
            "revision-2",
            "{}",
            "payload-hash-2",
            "[]",
            "pending",
            0,
            "{}",
            "2026-12-22T02:01:00+08:00",
            "2026-12-22T02:01:00+08:00",
        ),
    )
    store._core.execute(
        """INSERT INTO sync_outbox(event_id,entity_key,revision_hash,payload_json,payload_sha256,
           object_manifest_json,status,attempts,source_json,created_at,updated_at)
           VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
        (
            "failed-event",
            f"news:{article.url}",
            "revision-3",
            "{}",
            "payload-hash-3",
            "[]",
            "failed",
            2,
            "{}",
            "2026-12-22T02:02:00+08:00",
            "2026-12-22T02:03:00+08:00",
        ),
    )
    store._core.commit()

    output = tmp_path / "source-report.json"
    report = {item["id"]: item for item in store.source_report(output)}

    news = report["news"]
    assert news["latest_successful_fetch_at"] == "2026-12-22T01:00:00+08:00"
    assert news["latest_attempt_at"] == "2026-12-22T02:00:00+08:00"
    assert news["latest_article_url"] == article.url
    assert news["latest_article_title"] == "Latest notice"
    assert news["latest_article_seen_at"]
    assert news["retained_failure_urls"] == 1
    assert news["retained_failure_attempts"] == 1
    assert news["sync_event_denominator"] == news["sync_outbox_events"] == 4
    assert news["sync_denominator_basis"] == "sync_outbox_events"
    assert news["sync_acked_events"] == 2
    assert news["sync_pending_events"] == 1
    assert news["sync_failed_events"] == 1
    assert news["oldest_pending_event_created_at"] == "2026-12-22T02:01:00+08:00"
    assert news["latest_sync_failure_at"] == "2026-12-22T02:03:00+08:00"
    assert news["last_acked_event_lag_seconds"] == 17
    assert report["discover"]["discovery_only"] is True
    assert report["discover"]["sync_event_denominator"] == 0
    assert report["discover"]["latest_article_url"] is None
    assert json.loads(output.read_text(encoding="utf-8"))[0]["sync_event_denominator"] == 0
