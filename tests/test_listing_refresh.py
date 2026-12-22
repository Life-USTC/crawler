import asyncio
import json
from datetime import UTC, datetime, timedelta

import pytest

from tests.support import store_core
from ustc_crawler.crawl import AsyncCrawler, CrawlOptions, run_crawl
from ustc_crawler.models import FetchResponse, PageDocument, SourceConfig


def article_urls(host="science.sample.cn", count=6):
    return [f"https://{host}/2026/1217/c1a{1000 + i}/page.htm" for i in range(count)]


@pytest.mark.parametrize(
    ("status", "access", "depth", "count", "host", "refresh"),
    [
        (200, "public", 2, 6, "science.sample.cn", True),
        (200, "public", 2, 4, "science.sample.cn", False),
        (200, "public", 2, 6, "other.sample.cn", False),
        (200, "login_required", 2, 6, "science.sample.cn", False),
        (403, "auth_required", 2, 6, "science.sample.cn", False),
        (200, "public", 4, 6, "science.sample.cn", False),
    ],
)
def test_saved_public_listing_is_refreshed_without_indexing_shells(
    make_store, make_source_config, status, access, depth, count, host, refresh
):
    source = make_source_config(
        id="science",
        seed_urls=["https://science.sample.cn/"],
        allowed_hosts=["science.sample.cn"],
    )
    store = make_store(source)
    url = "https://science.sample.cn/17973/list.htm"
    store.enqueue(url, source.id, depth, source.seed_urls[0])
    store.save_page(
        PageDocument(
            requested_url=url,
            final_url=url,
            status=status,
            content_type="text/html",
            fetched_at="2026-12-01T00:00:00+08:00",
            title="栏目",
            canonical_url=url,
            html="<html>栏目</html>",
            links=[],
            images=[],
            page_kind="shell",
            access_mode=access,
            value_score=0,
        ),
        source.id,
        depth,
        source.seed_urls[0],
    )
    store.save_links(url, source.id, [(u, "page") for u in article_urls(host, count)])
    store.mark_done(url)
    store.reset_seeds_and_listings({source.id: set(source.seed_urls)})
    page = (
        store_core(store)
        .execute("SELECT page_kind,value_score FROM pages WHERE url=?", (url,))
        .fetchone()
    )
    frontier = (
        store_core(store).execute("SELECT status FROM frontier WHERE url=?", (url,)).fetchone()
    )
    assert frontier["status"] == ("pending" if refresh else "done")
    assert page["page_kind"] == ("news_listing" if refresh else "shell")
    assert page["value_score"] == 0
    assert store_core(store).execute("SELECT COUNT(*) FROM articles").fetchone()[0] == 0


def test_new_low_score_listing_remains_queued_on_the_next_incremental_run(tmp_path):
    async def run():
        crawler = AsyncCrawler(
            CrawlOptions(
                db_path=str(tmp_path / "crawler.sqlite"),
                data_dir=str(tmp_path / "data"),
                incremental=True,
            )
        )
        source = SourceConfig(
            id="science",
            name="Science",
            organization_level="college",
            seed_urls=["https://science.sample.cn/"],
            allowed_hosts=["science.sample.cn"],
        )
        crawler.sources = crawler.configured_sources = {source.id: source}
        crawler.store.add_source(source)
        url = "https://science.sample.cn/17973/list.htm"
        crawler.store.enqueue(url, source.id, 2, source.seed_urls[0])
        html = (
            "<html><body>"
            + "".join(f'<a href="{u}">详情</a>' for u in article_urls())
            + "</body></html>"
        )

        async def fetch(target, **kwargs):
            return FetchResponse(
                requested_url=target,
                final_url=target,
                status=200,
                content_type="text/html",
                headers={},
                body=html.encode(),
            )

        crawler.fetcher.fetch = fetch
        try:
            await crawler._process(url, source.id, 2, source.seed_urls[0])
            row = (
                store_core(crawler.store)
                .execute("SELECT page_kind,value_score FROM pages WHERE url=?", (url,))
                .fetchone()
            )
            assert row["page_kind"] == "news_listing"
            assert row["value_score"] < 16
            crawler.store.reset_seeds_and_listings({source.id: set(source.seed_urls)})
            crawler.store.filter_frontier()
            await crawler._seed_queue()
            assert url in [item[2] for item in crawler.queue._queue]
        finally:
            await crawler.close()

    asyncio.run(run())


@pytest.mark.parametrize("has_article", [False, True])
def test_duplicate_listing_keeps_refresh_while_duplicate_articles_stay_excluded(has_article):
    from ustc_crawler.scoring import score_page

    score = score_page(
        url="https://science.sample.cn/17973/list.htm",
        duplicate=True,
        has_article=has_article,
        article_links=article_urls(),
    )
    assert score.page_kind == ("duplicate" if has_article else "news_listing")
    assert score.value_score < 16


@pytest.mark.parametrize(
    "archive_path",
    [
        "17973/list18.htm",
        "xwbl/61.htm",
        "wsj_list.jsp?PAGENUM=9",
    ],
)
def test_current_channel_precedes_old_pagination_within_a_small_budget(
    make_store,
    make_source_config,
    archive_path,
):
    from ustc_crawler.scoring import url_priority

    source = make_source_config(
        id="science",
        seed_urls=["https://science.sample.cn/"],
        allowed_hosts=["science.sample.cn"],
    )
    store = make_store(source)
    current = "https://science.sample.cn/17973/list.htm"
    archive = "https://science.sample.cn/" + archive_path
    for url in (current, archive):
        store.enqueue(url, source.id, 2, source.seed_urls[0])
        store.save_page(
            PageDocument(
                requested_url=url,
                final_url=url,
                status=200,
                content_type="text/html",
                fetched_at="2026-12-01T00:00:00+08:00",
                title="栏目",
                canonical_url=url,
                html="",
                links=[],
                images=[],
                page_kind="news_listing",
                access_mode="public",
                value_score=0,
            ),
            source.id,
            2,
            source.seed_urls[0],
        )
        store.mark_done(url)
    store_core(store).execute(
        "UPDATE frontier SET fetched_at='2020-01-01T00:00:00+08:00' WHERE url=?", (archive,)
    )
    store_core(store).commit()
    store.reset_seeds_and_listings({source.id: set(source.seed_urls)})
    store.filter_frontier()
    assert [row["url"] for row in store.pending(limit=1)] == [current]
    assert url_priority(current, page_kind="news_listing") > url_priority(
        archive, page_kind="news_listing"
    )


@pytest.mark.parametrize(
    ("channel_path", "archive"),
    [
        ("17973/list.htm", False),
        ("17973/list18.htm", True),
        ("xwbl/61.htm", True),
        ("wsj_list.jsp?PAGENUM=9", True),
    ],
)
def test_secondary_source_continues_overdue_current_channels_after_seed_check(
    tmp_path, channel_path, archive
):
    source = SourceConfig(
        id="science",
        name="Science",
        organization_level="college",
        seed_urls=["https://science.sample.cn/"],
        allowed_hosts=["science.sample.cn"],
    )
    config = tmp_path / "sources.json"
    config.write_text(
        json.dumps(
            {
                "supplemental_sources": [
                    {
                        "id": source.id,
                        "name": source.name,
                        "allowed_hosts": source.allowed_hosts,
                        "seed_urls": source.seed_urls,
                    }
                ]
            }
        )
    )
    units = tmp_path / "units.json"
    units.write_text('{"units": []}')
    now = datetime.now().astimezone()

    async def run():
        crawler = AsyncCrawler(
            CrawlOptions(
                config_path=str(config),
                units_path=str(units),
                db_path=str(tmp_path / "crawler.sqlite"),
                data_dir=str(tmp_path / "data"),
                incremental=True,
                secondary_sources=1,
            )
        )
        try:
            crawler.store.add_source(source)
            seed = source.seed_urls[0]
            crawler.store.enqueue(seed, source.id)
            crawler.store.mark_done(seed)
            url = seed + channel_path
            crawler.store.enqueue(url, source.id, 2, seed)
            crawler.store.save_page(
                PageDocument(
                    requested_url=url,
                    final_url=url,
                    status=200,
                    content_type="text/html",
                    fetched_at=(now - timedelta(days=2)).isoformat(),
                    title="栏目",
                    canonical_url=url,
                    html="",
                    links=[],
                    images=[],
                    page_kind="news_listing",
                    access_mode="public",
                    value_score=0,
                ),
                source.id,
                2,
                seed,
            )
            crawler.prepare()
            assert list(crawler.sources) == ([] if archive else [source.id])
        finally:
            await crawler.close()

    asyncio.run(run())


def test_secondary_crawl_rotates_after_real_requests_with_overdue_listings(
    make_store, make_source_config, monkeypatch, tmp_path
):
    def source(name, *, with_seed=True, discovery_only=False):
        host = f"{name}.example.test"
        return make_source_config(
            id=name,
            allowed_hosts=[host],
            seed_urls=[f"https://{host}/"] if with_seed else [],
            discovery_only=discovery_only,
        )

    recent, first, second = [source(name) for name in ("a-recent", "b-first", "c-second")]
    seedless = source("d-seedless", with_seed=False)
    discovery = source("e-discovery", discovery_only=True)
    dormant = source("f-dormant", with_seed=False)
    primary = source("primary")
    supplemental = [recent, first, second, seedless, discovery, dormant]
    store = make_store([primary, *supplemental])
    units = tmp_path / "units.json"
    units.write_text('{"units":[]}', encoding="utf-8")
    now = datetime(2026, 12, 23, tzinfo=UTC)
    observed_at = now

    class CrawlClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return observed_at.astimezone(tz)

    monkeypatch.setattr("ustc_crawler.crawl.time.time", lambda: observed_at.timestamp())
    monkeypatch.setattr("ustc_crawler.crawl.datetime", CrawlClock)
    monkeypatch.setattr("ustc_crawler.store.utc_now", lambda: observed_at.isoformat())
    monkeypatch.setattr(
        "ustc_crawler.crawl.load_config",
        lambda path, include_supplemental=False: (
            [primary, *supplemental] if include_supplemental else [primary],
            "",
        ),
    )

    def capture(config, url, *, page_kind="news_listing", status=200):
        store.enqueue(url, config.id, 2, "", 300)
        store.save_page(
            PageDocument(
                requested_url=url,
                final_url=url,
                status=status,
                content_type="text/html",
                fetched_at=observed_at.isoformat(),
                title="",
                canonical_url=url,
                html="",
                links=[],
                images=[],
                page_kind=page_kind,
                access_mode="public",
            ),
            config.id,
            2,
        )

    for config, age in ((recent, 1), (first, 96), (second, 96), (discovery, 144)):
        observed_at = now - timedelta(hours=age)
        seed = config.seed_urls[0]
        store.enqueue(seed, config.id)
        store.mark_done(seed)
    # If the attachment-only request counted as a visit, this source would
    # lose its tie with the other equally old seed.
    observed_at = now - timedelta(seconds=1)
    failed_pdf = first.seed_urls[0] + "form.pdf"
    capture(first, failed_pdf, page_kind="error", status=503)
    store.mark_done(failed_pdf, "HTTP 503")

    observed_at = now - timedelta(days=12)
    capture(recent, recent.seed_urls[0] + "112/list.htm")
    for channel in (201, 202):
        capture(seedless, f"https://{seedless.allowed_hosts[0]}/{channel}/list.htm")
    observed_at = now - timedelta(days=6)
    capture(discovery, discovery.seed_urls[0] + "312/list.htm")
    observed_at = now - timedelta(days=30)
    capture(dormant, f"https://{dormant.allowed_hosts[0]}/410/list18.htm")

    requested = []

    async def fetch(self, url, **kwargs):
        requested.append(url)
        return FetchResponse(
            requested_url=url,
            final_url=url,
            status=503,
            content_type="text/html",
            headers={},
            body=b"",
            error="HTTP 503",
        )

    monkeypatch.setattr("ustc_crawler.crawl.Fetcher.fetch", fetch)
    options = CrawlOptions(
        db_path=str(store.db_path),
        data_dir=str(store.data_dir),
        units_path=str(units),
        incremental=True,
        news_first=False,
        secondary_sources=1,
        max_pages=1,
        max_pages_per_source=1,
        concurrency=1,
        delay=0,
    )
    for cycle, expected in enumerate((seedless, first, second, recent, seedless)):
        observed_at = now + timedelta(minutes=cycle)
        result = run_crawl(options)
        assert result["secondary_sources"] == [expected.id]
        assert result["processed"] == 1
        assert requested[-1].startswith(f"https://{expected.allowed_hosts[0]}/")
        if expected in (first, second, recent):
            # The sitemap consumes the only request. Its failed attempt
            # still advances the source even though its seed stays pending.
            assert requested[-1].endswith("sitemap.xml")
            assert store.last_seed_attempt(expected.id, expected.seed_urls) < now.timestamp()


def test_listing_evidence_counts_distinct_article_paths_not_navigation_or_host_names():
    from ustc_crawler.scoring import article_link_count

    base = "https://news.sample.cn/"
    navigation = [
        base + name + ".htm" for name in ("index", "xwbl", "djwh", "rcpy", "kyjz", "mtgz")
    ]
    assert article_link_count(base, navigation) == 0
    assert article_link_count(base, [base + "info/1055/1000.htm"] * 6) == 1
