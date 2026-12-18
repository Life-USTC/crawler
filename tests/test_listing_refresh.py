import asyncio
import json
from datetime import datetime, timedelta

import pytest

from tests.support import store_core
from ustc_crawler.crawl import AsyncCrawler, CrawlOptions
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


def test_listing_evidence_counts_distinct_article_paths_not_navigation_or_host_names():
    from ustc_crawler.scoring import article_link_count

    base = "https://news.sample.cn/"
    navigation = [
        base + name + ".htm" for name in ("index", "xwbl", "djwh", "rcpy", "kyjz", "mtgz")
    ]
    assert article_link_count(base, navigation) == 0
    assert article_link_count(base, [base + "info/1055/1000.htm"] * 6) == 1
