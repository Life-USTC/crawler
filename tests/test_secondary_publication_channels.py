from datetime import datetime, timedelta

import pytest

from tests.support import store_core
from ustc_crawler.crawl import CrawlOptions, run_crawl
from ustc_crawler.extract import extract_page
from ustc_crawler.models import FetchResponse, PageDocument
from ustc_crawler.sync.models import SHANGHAI

ROOT = "https://news.example.test/"
NOW = datetime(2026, 12, 23, 8, tzinfo=SHANGHAI)
ARTICLE = (
    "<html><body><article><h1>本周实验室开放安排</h1>"
    "<p>实验室将在本周开放，欢迎师生了解实验设备和实验教学安排。"
    "参观人员请提前预约，阅读课程安排及相关材料。</p></article></body></html>"
)


def _capture(store, source, url, captured, *, kind="news_listing", depth=1, status=200):
    store.save_page(
        PageDocument(
            url,
            url,
            status,
            "text/html",
            captured.isoformat(),
            "",
            url,
            "",
            [],
            [],
            page_kind=kind,
            access_mode="public" if status == 200 else "auth_required",
        ),
        source,
        depth,
    )


def _publication(store, source, url, day, *, status=200):
    article = extract_page(url, ARTICLE, "text/html", source).article
    article.published_at = day
    article.publication_type = "news"
    store.save_article(article)
    _capture(store, source, url, NOW - timedelta(days=1), kind="news_article", status=status)
    return article


def test_early_channel_evidence_requires_public_entry_and_exact_recent_article(
    make_store, make_source_config, monkeypatch
):
    source = make_source_config(allowed_hosts=["news.example.test", "alias.example.test"])
    store = make_store(source)
    captured = NOW - timedelta(days=1)
    monkeypatch.setattr("ustc_crawler.store.utc_now", lambda: captured.isoformat())
    _capture(store, source.id, ROOT, captured, depth=0)
    cases = {
        "1/list.htm": (ROOT, "2026-12-22", 200),
        "2/list.htm": (ROOT, "", 200),
        "3/list.htm": (ROOT, "2026-12-24", 200),
        "4/list.htm": (ROOT, "2026-12-23T16:00:00+08:00", 200),
        "5/list.htm": (ROOT, "2026-12-22", 403),
        "6/list4.htm": (ROOT, "2026-12-22", 200),
        "7/list.htm": ("https://alias.example.test/", "2026-12-22", 200),
        "8/list.htm": (ROOT, "2026-12-22", 200),
        "9/list.htm": (ROOT, "2026-11-22", 200),
        "10/list.htm": (ROOT, "2026-12-22", 200),
    }
    channels = []
    for index, (path, (host, day, status)) in enumerate(cases.items(), start=1):
        url = host + path
        article_url = ROOT + f"2026/1222/c1a{1000 + index}/page.htm"
        _capture(store, source.id, url, captured)
        _publication(store, source.id, article_url, day, status=status)
        if index != 8:
            channels.append((url, "page"))
        if index != 10:
            store.save_links(url, source.id, [(article_url, "page")])
        else:
            # A manually supplied frontier parent cannot replace an archived link.
            store.enqueue(article_url, source.id, 2, url)
    store.save_links(ROOT, source.id, channels)

    assert store.recent_publication_channels({ROOT}, NOW) == {
        ROOT + "1/list.htm": int(captured.timestamp())
    }


@pytest.mark.parametrize(
    ("max_pages", "per_source", "allowance"), [(5, 12, 0), (0, 6, 1), (12, 0, 2)]
)
def test_bounded_secondary_channel_turns_keep_seed_and_older_work(
    make_store, make_source_config, monkeypatch, tmp_path, max_pages, per_source, allowance
):
    store = make_store()
    source = make_source_config()
    units = tmp_path / "units.json"
    units.write_text('{"units":[]}', encoding="utf-8")
    observed = NOW - timedelta(days=2)

    class CrawlClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return observed.astimezone(tz)

    monkeypatch.setattr("ustc_crawler.crawl.datetime", CrawlClock)
    monkeypatch.setattr("ustc_crawler.crawl.time.time", lambda: observed.timestamp())
    monkeypatch.setattr("ustc_crawler.store.utc_now", lambda: observed.isoformat())
    monkeypatch.setattr(
        "ustc_crawler.crawl.load_config",
        lambda path, include_supplemental=False: ([source] if include_supplemental else [], ""),
    )
    articles = [ROOT + f"2026/1221/c1a{2000 + i}/page.htm" for i in range(6)]
    archive_articles = [ROOT + f"2026/1111/c1a{1000 + i}/page.htm" for i in range(6)]
    document = ROOT + "handout.pdf"
    for url in [*articles, *archive_articles]:
        day = "2026-12-21" if url in articles else "2026-11-11"
        article = _publication(store, source.id, url, day)
        store.enqueue(url, source.id, 2, ROOT)
        store.mark_done(url)
        if url == articles[0]:
            store.save_article_and_enqueue_for_sync(article, document_urls={document})

    old = [ROOT + f"{i}/list.htm" for i in range(30, 51)]
    productive = [ROOT + f"{i}/list.htm" for i in range(61, 65)]
    naturally_early = ROOT + "11/list.htm"
    observed = NOW - timedelta(days=6)
    for suffix in ("sitemap.xml", "wp-sitemap.xml"):
        url = ROOT + suffix
        store.enqueue(url, source.id, 0, ROOT)
        store.mark_done(url)
    for url in [ROOT, naturally_early, *old]:
        depth = int(url != ROOT)
        store.enqueue(url, source.id, depth, ROOT if depth else "")
        _capture(store, source.id, url, observed, depth=depth)
        store.mark_done(url)
    observed = NOW - timedelta(days=2)
    for url in [naturally_early, *productive]:
        if url in productive:
            store.enqueue(url, source.id, 1, ROOT)
            _capture(store, source.id, url, observed)
            store.mark_done(url)
        store.save_links(url, source.id, [(article, "page") for article in articles])
    store.save_links(
        ROOT, source.id, [(url, "page") for url in [naturally_early, *productive, *old]]
    )
    core = store_core(store)
    core.execute("UPDATE frontier SET attempts=10 WHERE url=?", (productive[0],))
    core.commit()
    # Let the ordinary source win the single source slot, then verify that
    # its document still gets the first request within that slot.
    observed = NOW - timedelta(minutes=15)
    store.enqueue(document, source.id, 3, articles[0])

    requests = []
    new_article = ROOT + "2026/1223/c1a3000/page.htm"

    async def fetch(self, url, **kwargs):
        requests.append(url)
        if url == document:
            return FetchResponse(url, url, 200, "application/pdf", {}, b"%PDF-example")
        if url == productive[0] and requests.count(url) == 1:
            return FetchResponse(url, url, 0, "", {}, b"", error="ReadTimeout: timed out")
        if url == new_article:
            return FetchResponse(url, url, 200, "text/html", {}, ARTICLE.encode())
        urls = archive_articles if url in old else articles
        if url == productive[1]:
            urls = [new_article, *articles]
        html = "<html><body>" + "".join(f'<a href="{u}">公告</a>' for u in urls) + "</body></html>"
        return FetchResponse(url, url, 200, "text/html", {}, html.encode())

    monkeypatch.setattr("ustc_crawler.crawl.Fetcher.fetch", fetch)
    options = CrawlOptions(
        db_path=str(store.db_path),
        data_dir=str(store.data_dir),
        units_path=str(units),
        incremental=True,
        secondary_sources=1,
        max_pages=max_pages,
        max_pages_per_source=per_source,
        concurrency=1,
        delay=0,
    )
    all_previous = set()
    for cycle in range(8 if allowance else 1):
        observed = NOW + timedelta(days=cycle)
        offset = len(requests)
        outcome = run_crawl(options)
        window = requests[offset:]
        assert outcome["processed"] == min(x for x in (max_pages, per_source) if x)
        assert ROOT in window and len(window) == outcome["processed"]
        assert set(old) & (set(window) - all_previous) or set(old) <= all_previous
        all_previous.update(window)
        if cycle == 0:
            assert window[0] == document and naturally_early in window
            assert [url for url in window if url in productive] == productive[:allowance]
            if allowance:
                saved = (
                    store_core(store)
                    .execute("SELECT status,page_kind FROM pages WHERE url=?", (productive[0],))
                    .fetchone()
                )
                assert tuple(saved.values()) == (0, "news_listing")
        if cycle == 1 and allowance == 1:
            assert productive[1] in window and productive[0] not in window
    if allowance:
        assert set(productive + old) <= all_previous
        assert requests.count(productive[0]) >= 2
        assert store.article_exists(new_article)
