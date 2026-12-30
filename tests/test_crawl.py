import asyncio
import json
import unittest
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from tests.support import store_core
from ustc_crawler.canonicalize import LARGE_VIDEO_SOURCE_ONLY, MAX_ARCHIVED_VIDEO_BYTES
from ustc_crawler.crawl import (
    AsyncCrawler,
    CrawlOptions,
    _is_after_since,
    _is_html,
    _parse_since,
)
from ustc_crawler.models import ArticleDocument, FetchResponse, ImageRef, PageDocument, SourceConfig
from ustc_crawler.store import Store
from ustc_crawler.sync.models import MAX_OBJECT_SIZE, SHANGHAI


class SecondaryCrawlTests(unittest.IsolatedAsyncioTestCase):
    async def test_due_sources_rotate_after_seed_attempts_and_keep_catalog_ownership(self) -> None:
        with TemporaryDirectory() as temp:
            directory = Path(temp)
            config = directory / "sources.yaml"
            config.write_text(
                """
sources:
  - {id: primary, name: Primary, allowed_hosts: [primary.example.test],
     seed_urls: [https://primary.example.test/]}
supplemental_sources:
  - {id: secondary, name: Secondary, allowed_hosts: [secondary.example.test],
     seed_urls: [https://secondary.example.test/]}
  - {id: discovery, name: Discovery, discovery_only: true, allowed_hosts: [discovery.example.test],
     seed_urls: [https://discovery.example.test/]}
""",
                encoding="utf-8",
            )
            units = directory / "units.json"
            units.write_text(
                json.dumps(
                    {
                        "units": [
                            {
                                "host": "unit.example.test",
                                "name": "Unit",
                                "url": "https://unit.example.test/",
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            options = CrawlOptions(
                config_path=str(config),
                units_path=str(units),
                db_path=str(directory / "crawler.sqlite"),
                data_dir=temp,
                incremental=True,
                secondary_sources=1,
            )
            attempted = datetime(2026, 12, 10, tzinfo=UTC)
            with patch("ustc_crawler.crawl.time.time", return_value=attempted.timestamp()):
                for source_id, host in (
                    ("discovery", "discovery"),
                    ("secondary", "secondary"),
                    ("unit-unit-example-test", "unit"),
                ):
                    crawler = AsyncCrawler(options)
                    try:
                        crawler.prepare()
                        self.assertEqual(list(crawler.sources), [source_id])
                        self.assertIn("primary", crawler.configured_sources)
                        self.assertTrue(crawler.configured_sources["discovery"].discovery_only)
                        with patch(
                            "ustc_crawler.store.utc_now", return_value=attempted.isoformat()
                        ):
                            crawler.store.mark_done(f"https://{host}.example.test/", "HTTP 503")
                    finally:
                        await crawler.close()
                complete = AsyncCrawler(options)
                try:
                    self.assertEqual((await complete.run())["secondary_sources"], [])
                finally:
                    await complete.close()
            options.secondary_sources = 4
            next_day = attempted + timedelta(days=1)
            with patch("ustc_crawler.crawl.time.time", return_value=next_day.timestamp()):
                next_round = AsyncCrawler(options)
                try:
                    next_round.prepare()
                    self.assertEqual(
                        list(next_round.sources), ["secondary", "unit-unit-example-test"]
                    )
                finally:
                    await next_round.close()


class SinceHelpersTests(unittest.TestCase):
    def test_parse_since_rejects_invalid_date(self) -> None:
        self.assertIsNone(_parse_since("not-a-date"))
        self.assertIsNone(_parse_since(""))

    def test_parse_since_keeps_explicit_timezone(self) -> None:
        parsed = _parse_since("2026-01-01T00:00:00+05:00")
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed.utcoffset(), timedelta(hours=5))

    def test_parse_since_fills_local_timezone_only_when_naive(self) -> None:
        parsed = _parse_since("2026-01-01")
        self.assertIsNotNone(parsed)
        self.assertIsNotNone(parsed.tzinfo)

    def test_is_after_since_handles_missing_or_invalid_dates(self) -> None:
        since = _parse_since("2025-01-01")
        self.assertTrue(_is_after_since("", since))
        self.assertTrue(_is_after_since("invalid", since))

    def test_binary_payload_is_not_html_even_when_mislabeled(self) -> None:
        self.assertFalse(
            _is_html(
                "text/html",
                "https://example.ustc.edu.cn/download",
                b"PK\x03\x04office document",
            )
        )


class IncrementalResetTests(unittest.TestCase):
    def test_reset_revisits_shallow_listings_but_not_deep_archive_pages(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            store = Store(root / "crawler.sqlite", root / "data")
            source = SourceConfig(
                id="news",
                name="测试新闻",
                organization_level="university",
                seed_urls=["https://news.example.test/"],
                allowed_hosts=["news.example.test"],
            )
            store.add_source(source)
            urls = {
                "seed": ("https://news.example.test/", 0),
                "shallow": ("https://news.example.test/channel/1.htm", 3),
                "deep": ("https://news.example.test/channel/100.htm", 20),
                "missing_sitemap": ("https://news.example.test/sitemap.xml", 0),
                "stale_seed": ("https://news.example.test/main.htm", 0),
            }
            for url, depth in urls.values():
                parent = urls["seed"][0] if url == urls["missing_sitemap"][0] else ""
                store.enqueue(url, "news", depth, parent, 500)
                store.save_page(
                    PageDocument(
                        requested_url=url,
                        final_url=url,
                        status=200,
                        content_type="text/html",
                        fetched_at="2026-08-01T00:00:00+08:00",
                        title="列表",
                        canonical_url=url,
                        html=f"<html><body>{url}</body></html>",
                        links=[],
                        images=[],
                        page_kind=(
                            "inaccessible"
                            if url
                            in {
                                urls["missing_sitemap"][0],
                                urls["stale_seed"][0],
                            }
                            else "news_listing"
                        ),
                    ),
                    "news",
                    depth,
                )
                store.mark_done(url)
            store.mark_done(urls["missing_sitemap"][0], "http 404")
            store.mark_done(urls["stale_seed"][0], "http 404")

            # Simulate an interrupted older incremental run.
            store_core(store).execute(
                "UPDATE frontier SET status='pending' WHERE url=?",
                (urls["deep"][0],),
            )
            store_core(store).commit()

            store.reset_seeds_and_listings(
                {
                    "news": {
                        urls["seed"][0],
                    }
                }
            )
            statuses = {
                row["url"]: row["status"]
                for row in store_core(store).execute("SELECT url,status FROM frontier")
            }
            store.close()

        self.assertEqual(statuses[urls["seed"][0]], "pending")
        self.assertEqual(statuses[urls["shallow"][0]], "pending")
        self.assertEqual(statuses[urls["deep"][0]], "done")
        self.assertEqual(statuses[urls["missing_sitemap"][0]], "error")
        self.assertEqual(statuses[urls["stale_seed"][0]], "error")


class VerifiedProtocolListingTwinTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.source = SourceConfig(
            id="news",
            name="测试新闻",
            organization_level="university",
            seed_urls=["https://news.example.test/"],
            allowed_hosts=["news.example.test"],
        )
        self.crawler = AsyncCrawler(
            CrawlOptions(
                db_path=str(self.root / "crawler.sqlite"),
                data_dir=str(self.root / "data"),
                incremental=True,
                news_first=True,
            )
        )
        self.crawler.store.add_source(self.source)
        self.crawler.sources = {"news": self.source}
        self.crawler.configured_sources = {"news": self.source}

    async def asyncTearDown(self) -> None:
        await self.crawler.close()

    def _capture_listing(
        self,
        url: str,
        *,
        body: str = "<html><body>当前栏目</body></html>",
        page_kind: str = "news_listing",
        access_mode: str = "public",
        blocked: bool = False,
        depth: int = 2,
        parent: str = "https://news.example.test/channel.htm",
        source_id: str = "news",
    ) -> None:
        self.crawler.store.enqueue(url, source_id, depth, parent, 500)
        self.crawler.store.save_page(
            PageDocument(
                requested_url=url,
                final_url=url,
                status=200,
                content_type="text/html",
                fetched_at=datetime.now(UTC).isoformat(),
                title="当前栏目",
                canonical_url=url,
                html=body,
                links=[],
                images=[],
                blocked_by_robots=blocked,
                page_kind=page_kind,
                access_mode=access_mode,
            ),
            source_id,
            depth,
            parent,
        )
        self.crawler.store.mark_done(url)

    async def test_verified_twin_queues_https_once_and_keeps_http_for_recovery(self) -> None:
        http_url = "http://news.example.test/list1.htm?type=current"
        https_url = "https://news.example.test/list1.htm?type=current"
        middle_url = "https://news.example.test/middle.htm"
        self._capture_listing(http_url)
        self._capture_listing(https_url)
        self._capture_listing(middle_url, body="<html><body>另一个栏目</body></html>")
        store_core(self.crawler.store).executemany(
            "UPDATE frontier SET fetched_at=? WHERE url=?",
            [
                ("2020-01-01T00:00:00Z", http_url),
                ("2021-01-01T00:00:00Z", middle_url),
                ("2022-01-01T00:00:00Z", https_url),
            ],
        )
        store_core(self.crawler.store).commit()
        self.crawler.store.reset_seeds_and_listings({"news": set()})

        await self.crawler._seed_queue()

        queued = [self.crawler.queue.get_nowait()[2] for _ in range(self.crawler.queue.qsize())]
        self.assertEqual(queued, [https_url, middle_url])
        rows = {
            row["url"]: (row["status"], row["last_error"])
            for row in store_core(self.crawler.store).execute(
                "SELECT url,status,last_error FROM frontier WHERE url IN (?,?)",
                (http_url, https_url),
            )
        }
        self.assertEqual(rows[http_url][0], "filtered")
        self.assertIn("verified HTTP/HTTPS listing twin", rows[http_url][1])
        self.assertEqual(rows[https_url], ("pending", ""))

        self.crawler.store.mark_done(https_url)
        self.crawler.store.reset_seeds_and_listings({"news": set()})
        await self.crawler._seed_queue()
        refreshed = [self.crawler.queue.get_nowait()[2] for _ in range(self.crawler.queue.qsize())]
        self.assertEqual(refreshed, [middle_url, https_url])

        self.crawler.store.mark_done(https_url, "HTTP 503")
        self.crawler.store.reset_seeds_and_listings({"news": set()})
        await self.crawler._seed_queue()
        retried = {self.crawler.queue.get_nowait()[2] for _ in range(self.crawler.queue.qsize())}
        self.assertEqual(retried, {http_url, https_url, middle_url})

    async def test_changed_or_missing_digest_does_not_coalesce(self) -> None:
        changed_http = "http://news.example.test/changed.htm"
        changed_https = "https://news.example.test/changed.htm"
        missing_http = "http://news.example.test/missing.htm"
        missing_https = "https://news.example.test/missing.htm"
        self._capture_listing(changed_http, body="<p>old version</p>")
        self._capture_listing(changed_https, body="<p>new version</p>")
        self._capture_listing(missing_http)
        self._capture_listing(missing_https)
        store_core(self.crawler.store).execute(
            "UPDATE pages SET sha256='' WHERE url=?", (missing_http,)
        )
        store_core(self.crawler.store).commit()
        self.crawler.store.reset_seeds_and_listings({"news": set()})

        duplicates = self.crawler.store.verified_http_listing_twins(
            [changed_http, changed_https, missing_http, missing_https]
        )

        self.assertEqual(duplicates, {})

    async def test_old_http_capture_is_rechecked_and_recent_match_keeps_its_marker(self) -> None:
        http_url = "http://news.example.test/recheck.htm"
        https_url = "https://news.example.test/recheck.htm"
        self._capture_listing(http_url)
        self._capture_listing(https_url)
        self.crawler.store.reset_seeds_and_listings({"news": set()})
        self.crawler.store.defer_verified_http_listing_twin(http_url, https_url)
        self.crawler.store.reset_seeds_and_listings({"news": set()})
        store_core(self.crawler.store).execute(
            "UPDATE pages SET fetched_at='2000-01-01T00:00:00Z' WHERE url=?", (http_url,)
        )
        store_core(self.crawler.store).commit()

        await self.crawler._seed_queue()

        queued = {self.crawler.queue.get_nowait()[2] for _ in range(self.crawler.queue.qsize())}
        self.assertEqual(queued, {http_url, https_url})
        now = datetime.now(UTC).isoformat()
        store_core(self.crawler.store).execute(
            "UPDATE pages SET fetched_at=? WHERE url IN (?,?)", (now, http_url, https_url)
        )
        store_core(self.crawler.store).commit()
        self.crawler.store.mark_done(http_url)
        self.crawler.store.mark_done(https_url)
        self.crawler.store.reset_seeds_and_listings({"news": set()})

        duplicates = self.crawler.store.verified_http_listing_twins([http_url, https_url])

        self.assertEqual(duplicates, {http_url: True})

    async def test_small_budget_keeps_independent_columns_rotating_after_first_merge(self) -> None:
        http_url = "http://news.example.test/list1.htm"
        https_url = "https://news.example.test/list1.htm"
        independent = [
            "https://news.example.test/column-a.htm",
            "https://news.example.test/column-b.htm",
            "https://news.example.test/column-c.htm",
        ]
        self._capture_listing(http_url)
        self._capture_listing(https_url)
        for index, url in enumerate(independent):
            self._capture_listing(url, body=f"<p>栏目 {index}</p>")
        store_core(self.crawler.store).executemany(
            "UPDATE frontier SET fetched_at=? WHERE url=?",
            [
                ("2020-01-01T00:00:00Z", http_url),
                ("2021-01-01T00:00:00Z", independent[0]),
                ("2022-01-01T00:00:00Z", independent[1]),
                ("2023-01-01T00:00:00Z", https_url),
                ("2024-01-01T00:00:00Z", independent[2]),
            ],
        )
        store_core(self.crawler.store).commit()
        self.crawler.store.reset_seeds_and_listings({"news": set()})

        await self.crawler._seed_queue()
        first_round = [
            self.crawler.queue.get_nowait()[2] for _ in range(self.crawler.queue.qsize())
        ]
        self.assertEqual(first_round, [https_url, *independent])
        for url in first_round[:2]:  # Existing per-source budget is two requests.
            self.crawler.store.mark_done(url)

        self.crawler.store.reset_seeds_and_listings({"news": set()})
        await self.crawler._seed_queue()
        second_round = [
            self.crawler.queue.get_nowait()[2] for _ in range(self.crawler.queue.qsize())
        ]

        self.assertEqual(second_round[:2], independent[1:])

    async def test_403_on_age_recheck_stays_out_of_later_refreshes(self) -> None:
        http_url = "http://news.example.test/recheck-403.htm"
        https_url = "https://news.example.test/recheck-403.htm"
        self._capture_listing(http_url)
        self._capture_listing(https_url)
        self.crawler.store.reset_seeds_and_listings({"news": set()})
        self.crawler.store.defer_verified_http_listing_twin(http_url, https_url)
        self.crawler.store.reset_seeds_and_listings({"news": set()})
        store_core(self.crawler.store).execute(
            "UPDATE pages SET fetched_at='2000-01-01T00:00:00Z' WHERE url=?", (http_url,)
        )
        store_core(self.crawler.store).commit()

        await self.crawler._seed_queue()
        while not self.crawler.queue.empty():
            self.crawler.queue.get_nowait()
        self.crawler.store.save_page(
            PageDocument(
                requested_url=http_url,
                final_url=http_url,
                status=403,
                content_type="text/html",
                fetched_at="2026-12-22T12:00:00+08:00",
                title="",
                canonical_url=http_url,
                html="",
                links=[],
                images=[],
                page_kind="inaccessible",
                access_mode="restricted",
            ),
            "news",
            2,
            "https://news.example.test/channel.htm",
        )
        self.crawler.store.mark_done(http_url, "HTTP 403")
        self.crawler.store.mark_done(https_url)
        self.crawler.store.reset_seeds_and_listings({"news": set()})

        await self.crawler._seed_queue()

        queued = {self.crawler.queue.get_nowait()[2] for _ in range(self.crawler.queue.qsize())}
        self.assertEqual(queued, {https_url})

    async def test_nonpublic_blocked_archival_or_different_context_is_not_coalesced(self) -> None:
        pairs = [
            ("private", {"access_mode": "restricted"}),
            ("blocked", {"blocked": True}),
            ("archive", {"url": "http://news.example.test/archive/list2.htm"}),
            ("not-listing", {"page_kind": "page"}),
        ]
        http_urls = []
        for label, options in pairs:
            http_url = options.pop("url", f"http://news.example.test/{label}.htm")
            https_url = "https:" + http_url[5:]
            self._capture_listing(http_url, **options)
            self._capture_listing(https_url, **options)
            http_urls.append(http_url)

        context_http = "http://news.example.test/context.htm"
        context_https = "https://news.example.test/context.htm"
        self._capture_listing(context_http, parent="https://news.example.test/other.htm")
        self._capture_listing(context_https)
        http_urls.append(context_http)

        depth_http = "http://news.example.test/depth.htm"
        self._capture_listing(depth_http, depth=2)
        self._capture_listing("https://news.example.test/depth.htm", depth=3)
        http_urls.append(depth_http)

        query_http = "http://news.example.test/query.htm?channel=a"
        self._capture_listing(query_http)
        self._capture_listing("https://news.example.test/query.htm?channel=b")
        http_urls.append(query_http)

        page_one_http = "http://news.example.test/list.htm"
        self._capture_listing(page_one_http)
        self._capture_listing("https://news.example.test/list1.htm")
        http_urls.append(page_one_http)

        other_source = SourceConfig(
            id="other",
            name="另一个来源",
            organization_level="university",
            seed_urls=["https://news.example.test/"],
            allowed_hosts=["news.example.test"],
        )
        self.crawler.store.add_source(other_source)
        source_http = "http://news.example.test/source.htm"
        self._capture_listing(source_http)
        self._capture_listing("https://news.example.test/source.htm", source_id="other")
        http_urls.append(source_http)
        self.crawler.store.reset_seeds_and_listings({"news": set(), "other": set()})

        duplicates = self.crawler.store.verified_http_listing_twins(http_urls)

        self.assertEqual(duplicates, {})


class CrawlSinceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.temp_dir = TemporaryDirectory()
        root = Path(self.temp_dir.name)
        self.data_dir = root / "data"
        self.db_path = self.data_dir / "crawler.sqlite"
        self.store = Store(self.db_path, self.data_dir)
        self.store.add_source(
            SourceConfig(
                id="news",
                name="测试新闻",
                organization_level="university",
                seed_urls=["https://news.example.test/"],
                allowed_hosts=["news.example.test"],
            )
        )
        self.store.close()

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def _crawler(self, since: str = "") -> AsyncCrawler:
        options = CrawlOptions(
            db_path=str(self.db_path),
            data_dir=str(self.data_dir),
            since=since,
            news_first=True,
        )
        crawler = AsyncCrawler(options)
        crawler.sources = {
            "news": SourceConfig(
                id="news",
                name="测试新闻",
                organization_level="university",
                seed_urls=["https://news.example.test/"],
                allowed_hosts=["news.example.test"],
            )
        }
        crawler.enqueued = set()
        return crawler

    async def test_spilled_response_is_removed_after_processing_exception(self) -> None:
        url = "https://news.example.test/article/ordinary"
        path = self.data_dir / ".downloads" / "download-test"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"<html>error response</html>")
        crawler = self._crawler()
        limits: list[int | None] = []

        async def fake_fetch(requested: str, *, max_bytes: int | None = None) -> FetchResponse:
            limits.append(max_bytes)
            return FetchResponse(
                requested_url=requested,
                final_url=requested,
                status=404,
                content_type="text/html",
                headers={},
                body=b"",
                body_path=str(path),
            )

        crawler.fetcher.fetch = fake_fetch
        try:
            with patch.object(crawler.store, "mark_done", side_effect=RuntimeError("test")):
                with self.assertRaisesRegex(RuntimeError, "test"):
                    await crawler._process(url, "news", 1, "")
            self.assertEqual(limits, [None])
            self.assertFalse(path.exists())
        finally:
            await crawler.close()

    async def test_oversized_video_is_filtered_without_retry_or_asset_record(self) -> None:
        url = "https://news.example.test/download.pdf"
        parent = "https://news.example.test/article/1"
        path = self.data_dir / "video-response"
        with path.open("wb") as handle:
            handle.write(b"\0\0\0\x18ftypisom\0\0\0\0isomavc1")
            handle.truncate(MAX_ARCHIVED_VIDEO_BYTES + 1)
        crawler = self._crawler()
        crawler.store.enqueue(url, "news", 2, parent)

        async def fake_fetch(requested: str, *, max_bytes: int | None = None) -> FetchResponse:
            return FetchResponse(
                requested_url=requested,
                final_url=requested,
                status=200,
                content_type="application/pdf",
                headers={},
                body=b"",
                body_path=str(path),
            )

        crawler.fetcher.fetch = fake_fetch
        try:
            await crawler._process(url, "news", 2, parent)
            core = store_core(crawler.store)
            row = core.execute(
                "SELECT status,last_error,attempts FROM frontier WHERE url=?", (url,)
            ).fetchone()
            self.assertEqual(
                (row["status"], row["last_error"], row["attempts"]),
                ("filtered", LARGE_VIDEO_SOURCE_ONLY, 1),
            )
            self.assertFalse(crawler.store.enqueue(url, "news", 2, parent, revive_current=True))
            self.assertIsNone(core.execute("SELECT url FROM assets WHERE url=?", (url,)).fetchone())
            self.assertEqual(crawler.errors, 0)
            self.assertFalse(path.exists())
        finally:
            await crawler.close()

    async def test_seed_queue_skips_urls_older_than_since(self) -> None:
        cutoff = (date.today() - timedelta(days=30)).isoformat()
        old = (date.today() - timedelta(days=60)).isoformat()
        new = date.today().isoformat()
        store = Store(self.db_path, self.data_dir)
        store.enqueue("https://news.example.test/old/article.htm", "news", 1, "parent", 100)
        store.enqueue("https://news.example.test/new/article.htm", "news", 1, "parent", 100)
        store.save_article_hint("https://news.example.test/old/article.htm", old, "parent")
        store.save_article_hint("https://news.example.test/new/article.htm", new, "parent")
        store.close()

        crawler = self._crawler(since=cutoff)
        await crawler._seed_queue()
        await crawler.close()

        store = Store(self.db_path, self.data_dir)
        statuses = {
            row["url"]: row["status"]
            for row in store_core(store).execute("SELECT url, status FROM frontier").fetchall()
        }
        self.assertEqual(statuses["https://news.example.test/old/article.htm"], "filtered")
        self.assertEqual(statuses["https://news.example.test/new/article.htm"], "pending")
        store.close()

    async def test_seed_queue_applies_max_depth_to_persisted_frontier(self) -> None:
        url = "https://news.example.test/archive/deep.htm"
        store = Store(self.db_path, self.data_dir)
        store.enqueue(url, "news", 7, "https://news.example.test/archive/", 100)
        store.close()

        crawler = self._crawler()
        crawler.options.max_depth = 6
        await crawler._seed_queue()
        self.assertTrue(crawler.queue.empty())
        await crawler.close()

        store = Store(self.db_path, self.data_dir)
        row = (
            store_core(store)
            .execute("SELECT status,last_error FROM frontier WHERE url=?", (url,))
            .fetchone()
        )
        self.assertEqual(row["status"], "filtered")
        self.assertEqual(row["last_error"], "depth 7 exceeds max depth 6")
        store.close()

    async def test_incremental_seed_queue_skips_existing_non_publication_page(self) -> None:
        url = "https://news.example.test/course/resource.htm"
        store = Store(self.db_path, self.data_dir)
        store.enqueue(url, "news", 2, "https://news.example.test/", 100)
        store.save_page(
            PageDocument(
                requested_url=url,
                final_url=url,
                status=200,
                content_type="text/html",
                fetched_at="2026-08-01T00:00:00+08:00",
                title="课程资料",
                canonical_url=url,
                html="<html><body>课程资料</body></html>",
                links=[],
                images=[],
                page_kind="course_resource",
                access_mode="public",
                value_score=40,
            ),
            "news",
            2,
        )
        store_core(store).execute("UPDATE frontier SET status='pending' WHERE url=?", (url,))
        store_core(store).commit()
        store.close()

        crawler = self._crawler()
        crawler.options.incremental = True
        await crawler._seed_queue()
        self.assertTrue(crawler.queue.empty())
        await crawler.close()

        store = Store(self.db_path, self.data_dir)
        row = (
            store_core(store)
            .execute("SELECT status,last_error FROM frontier WHERE url=?", (url,))
            .fetchone()
        )
        self.assertEqual(row["status"], "filtered")
        self.assertEqual(row["last_error"], "incremental skip: existing course_resource page")
        store.close()

    async def test_enqueue_skips_old_article_hint(self) -> None:
        cutoff = date.today().isoformat()
        old = (date.today() - timedelta(days=1)).isoformat()
        store = Store(self.db_path, self.data_dir)
        store.enqueue("https://news.example.test/old/article.htm", "news", 1, "parent", 100)
        store.save_article_hint("https://news.example.test/old/article.htm", old, "parent")
        store.close()

        crawler = self._crawler(since=cutoff)
        source = crawler.sources["news"]
        await crawler._enqueue("https://news.example.test/old/article.htm", source, 1, "parent")
        await crawler.close()

        store = Store(self.db_path, self.data_dir)
        row = (
            store_core(store)
            .execute(
                "SELECT status FROM frontier WHERE url=?",
                ("https://news.example.test/old/article.htm",),
            )
            .fetchone()
        )
        self.assertIsNotNone(row)
        self.assertEqual(row["status"], "filtered")
        store.close()

    async def test_shallow_rediscovery_recovers_filtered_channel_and_cooled_error(self) -> None:
        crawler = self._crawler()
        self.addAsyncCleanup(crawler.close)
        crawler.options.incremental = True
        source = crawler.sources["news"]
        seed = source.seed_urls[0]
        channel, article = seed + "xwbl.htm", seed + "info/1048/97042.htm"
        store = crawler.store
        store.enqueue(channel, "news", 5, seed)
        store.mark_filtered(channel, "incremental skip: undated deep link")
        store.enqueue(article, "news", 2, channel)
        store.mark_done(article, "http 404")
        db = store_core(store)
        db.execute("UPDATE frontier SET attempts=5 WHERE url=?", (article,))
        db.commit()
        await crawler._enqueue(article, source, 2, channel)
        self.assertTrue(crawler.queue.empty())
        db.execute("UPDATE frontier SET fetched_at='2020-01-01T00:00:00Z' WHERE url=?", (article,))
        db.commit()
        self.assertFalse(store.enqueue(article, "news", 5, channel))
        await crawler._enqueue(channel, source, 1, seed)
        await crawler._enqueue(article, source, 2, channel)
        self.assertEqual({r["url"]: r["depth"] for r in store.pending()}, {channel: 1, article: 2})
        store.mark_processing(article)
        store.mark_done(article, "http 404")
        self.assertFalse(store.enqueue(article, "news", 2, channel))

    async def test_pending_retry_survives_incremental_restart_after_error_page(self) -> None:
        crawler = self._crawler()
        self.addAsyncCleanup(crawler.close)
        crawler.options.incremental = True
        seed = crawler.sources["news"].seed_urls[0]
        url = seed + "xwbl.htm"
        store = crawler.store
        store.enqueue(url, "news", 1, seed)
        store.save_page(
            PageDocument(
                requested_url=url,
                final_url=url,
                status=404,
                content_type="text/html",
                fetched_at="2026-08-01T00:00:00+08:00",
                title="",
                canonical_url=url,
                html="",
                links=[],
                images=[],
                page_kind="error",
                value_score=0,
            ),
            "news",
            1,
            seed,
        )
        store.mark_done(url, "http 404")
        store.mark_filtered(url, "incremental skip: undated deep link")
        self.assertEqual(
            store_core(store)
            .execute("SELECT status FROM frontier WHERE url=?", (url,))
            .fetchone()["status"],
            "error",
        )
        self.assertTrue(store.enqueue(url, "news", 1, seed))
        store.filter_frontier()
        await crawler._seed_queue()
        self.assertEqual(crawler.queue.get_nowait()[2], url)

    async def test_incremental_seed_promotion_and_listing_rotation(self) -> None:
        crawler = self._crawler()
        self.addAsyncCleanup(crawler.close)
        store = crawler.store
        seed = crawler.sources["news"].seed_urls[0]
        first, second = seed + "first/", seed + "second/"
        for url, depth in ((seed, 2), (first, 1), (second, 2)):
            store.enqueue(url, "news", depth, first, 100)
        store.mark_done(seed)
        store.mark_done(first)
        store.reset_seeds_and_listings({"news": {seed}})
        self.assertEqual(
            [(r["depth"], r["discovered_from"]) for r in store.pending() if r["url"] == seed],
            [(0, "")],
        )
        db = store_core(store)
        db.execute("UPDATE frontier SET status='pending' WHERE url=?", (first,))
        db.commit()
        self.assertEqual([r["url"] for r in store.pending()], [seed, second, first])

    async def test_incremental_enqueue_skips_undated_deep_link(self) -> None:
        url = "https://news.example.test/archive/article.htm"
        store = Store(self.db_path, self.data_dir)
        store.enqueue(url, "news", 5, "https://news.example.test/archive/list.htm", 500)
        store.close()
        crawler = self._crawler()
        crawler.options.incremental = True
        crawler.source_since = {"news": _parse_since(date.today().isoformat())}
        source = crawler.sources["news"]

        await crawler._enqueue(
            url,
            source,
            5,
            "https://news.example.test/archive/list.htm",
        )
        await crawler.close()

        store = Store(self.db_path, self.data_dir)
        row = (
            store_core(store)
            .execute(
                "SELECT status,last_error FROM frontier WHERE url=?",
                (url,),
            )
            .fetchone()
        )
        self.assertIsNotNone(row)
        self.assertEqual(row["status"], "filtered")
        self.assertEqual(row["last_error"], "incremental skip: undated deep link")
        store.close()

    async def test_incremental_new_source_also_skips_undated_deep_link(self) -> None:
        url = "https://news.example.test/archive/deep.htm"
        crawler = self._crawler()
        crawler.options.incremental = True

        await crawler._enqueue(
            url,
            crawler.sources["news"],
            5,
            "https://news.example.test/archive/list.htm",
        )
        await crawler.close()

        store = Store(self.db_path, self.data_dir)
        row = store_core(store).execute("SELECT 1 FROM frontier WHERE url=?", (url,)).fetchone()
        self.assertIsNone(row)
        store.close()

    async def test_seed_queue_filters_uploaded_html_attachments(self) -> None:
        url = (
            "https://news.example.test/_upload/article/files/7d/f9/"
            "033cd3b84a9d8a16b2b2eb9987e6/W020150417520333865223.htm"
        )
        store = Store(self.db_path, self.data_dir)
        store.enqueue(url, "news", 2, "https://news.example.test/article/1", 500)
        store.close()

        crawler = self._crawler()
        await crawler._seed_queue()
        self.assertTrue(crawler.queue.empty())
        await crawler.close()

        store = Store(self.db_path, self.data_dir)
        row = (
            store_core(store)
            .execute("SELECT status,last_error FROM frontier WHERE url=?", (url,))
            .fetchone()
        )
        self.assertIsNotNone(row)
        self.assertEqual(row["status"], "filtered")
        self.assertEqual(row["last_error"], "uploaded HTML attachment")
        store.close()

    async def test_url_date_wins_over_stale_listing_hint(self) -> None:
        url = "https://news.example.test/2026/0830/c1a2/page.htm"
        store = Store(self.db_path, self.data_dir)
        store.save_article_hint(url, "2026-08-18", "https://news.example.test/list.htm")
        store.close()

        crawler = self._crawler()
        crawler.options.incremental = True
        crawler.source_since = {"news": _parse_since("2026-08-30")}
        await crawler._enqueue(
            url,
            crawler.sources["news"],
            2,
            "https://news.example.test/list.htm",
        )
        await crawler.close()

        store = Store(self.db_path, self.data_dir)
        row = (
            store_core(store)
            .execute("SELECT status,last_error FROM frontier WHERE url=?", (url,))
            .fetchone()
        )
        self.assertIsNotNone(row)
        self.assertEqual(row["status"], "pending")
        self.assertFalse(row["last_error"])
        store.close()

    async def test_process_does_not_save_article_older_than_since(self) -> None:
        cutoff = date.today().isoformat()
        yesterday = (date.today() - timedelta(days=1)).isoformat()
        html = f"""<html><body><article>
          <h1>昨日新闻</h1>
          <div class='info-bar'><time>发布时间：{yesterday}</time></div>
          <p>这是足够长的正文内容，用来验证早于 --since 的文章不会被写入 articles 表。</p>
          <p>第二段正文确保页面得分可以达到索引阈值。</p>
        </article></body></html>"""

        crawler = self._crawler(since=cutoff)

        async def fake_fetch(url: str, *, max_bytes: int | None = None) -> FetchResponse:
            return FetchResponse(
                requested_url=url,
                final_url=url,
                status=200,
                content_type="text/html",
                headers={"content-type": "text/html"},
                body=html.encode("utf-8"),
            )

        crawler.fetcher.fetch = fake_fetch
        await crawler._process("https://news.example.test/article/1", "news", 0, "")
        await crawler.close()

        store = Store(self.db_path, self.data_dir)
        article = (
            store_core(store)
            .execute(
                "SELECT url FROM articles WHERE url=?",
                ("https://news.example.test/article/1",),
            )
            .fetchone()
        )
        self.assertIsNone(article)
        store.close()

    async def test_process_saves_recent_article_when_since_is_set(self) -> None:
        cutoff = (date.today() - timedelta(days=7)).isoformat()
        recent = (date.today() - timedelta(days=1)).isoformat()
        html = f"""<html><body><article>
          <h1>近日新闻</h1>
          <div class='info-bar'><time>发布时间：{recent}</time></div>
          <p>这是足够长的正文内容，用来验证晚于 --since 的文章仍然会被正常写入 articles 表。</p>
          <p>第二段正文确保页面得分可以达到索引阈值。</p>
        </article></body></html>"""

        crawler = self._crawler(since=cutoff)

        async def fake_fetch(url: str, *, max_bytes: int | None = None) -> FetchResponse:
            return FetchResponse(
                requested_url=url,
                final_url=url,
                status=200,
                content_type="text/html",
                headers={"content-type": "text/html"},
                body=html.encode("utf-8"),
            )

        crawler.fetcher.fetch = fake_fetch
        await crawler._process("https://news.example.test/article/2", "news", 0, "")
        await crawler.close()

        store = Store(self.db_path, self.data_dir)
        article = (
            store_core(store)
            .execute(
                "SELECT url FROM articles WHERE url=?",
                ("https://news.example.test/article/2",),
            )
            .fetchone()
        )
        self.assertIsNotNone(article)
        store.close()

    async def test_process_saves_unseen_shallow_gap_older_than_incremental_cutoff(self) -> None:
        cutoff = date.today()
        yesterday = (cutoff - timedelta(days=1)).isoformat()
        html = f"""<html><body><article>
          <h1>增量截止日前的新闻</h1>
          <div class='info-bar'><time>发布时间：{yesterday}</time></div>
          <p>这是足够长的正文内容，用来验证按来源计算的增量截止日期会在最终保存时生效。</p>
          <p>第二段正文确保页面得分可以达到索引阈值。</p>
        </article></body></html>"""

        crawler = self._crawler()
        crawler.source_since = {"news": _parse_since(cutoff.isoformat())}

        async def fake_fetch(url: str, *, max_bytes: int | None = None) -> FetchResponse:
            return FetchResponse(
                requested_url=url,
                final_url=url,
                status=200,
                content_type="text/html",
                headers={"content-type": "text/html"},
                body=html.encode("utf-8"),
            )

        crawler.fetcher.fetch = fake_fetch
        await crawler._process("https://news.example.test/article/3", "news", 0, "")
        await crawler.close()

        store = Store(self.db_path, self.data_dir)
        article = (
            store_core(store)
            .execute(
                "SELECT url FROM articles WHERE url=?",
                ("https://news.example.test/article/3",),
            )
            .fetchone()
        )
        self.assertIsNotNone(article)
        store.close()

    async def test_incremental_refetch_refreshes_old_article_without_expanding_archive(
        self,
    ) -> None:
        cutoff = date.today()
        yesterday = (cutoff - timedelta(days=1)).isoformat()
        url = "https://news.example.test/article/4"
        archive_url = "https://news.example.test/archive/related.htm"
        store = Store(self.db_path, self.data_dir)
        store.save_article(
            ArticleDocument(
                url=url,
                source_id="news",
                title="原始标题",
                author="",
                published_at=yesterday,
                updated_at="",
                category="",
                summary="",
                body_html="<p>原始正文</p>",
                body_text="原始正文",
                body_markdown="原始正文",
                extraction_method="test",
                source_page_url=url,
            )
        )
        store.close()
        html = f"""<html><body><article>
          <h1>刷新后的旧标题</h1>
          <div class='info-bar'><time>发布时间：{yesterday}</time></div>
          <p>这是足够长的正文内容，用来验证增量重访不会删除或者覆盖已有的旧文章。</p>
          <p>第二段正文确保页面得分可以达到索引阈值。</p>
          <a href='{archive_url}'>相关文章</a>
        </article></body></html>"""
        crawler = self._crawler()
        crawler.options.incremental = True
        crawler.source_since = {"news": _parse_since(cutoff.isoformat())}

        async def fake_fetch(requested_url: str, *, max_bytes: int | None = None) -> FetchResponse:
            return FetchResponse(
                requested_url=requested_url,
                final_url=requested_url,
                status=200,
                content_type="text/html",
                headers={"content-type": "text/html"},
                body=html.encode("utf-8"),
            )

        crawler.fetcher.fetch = fake_fetch
        await crawler._process(url, "news", 1, "https://news.example.test/")
        await crawler.close()

        store = Store(self.db_path, self.data_dir)
        article = (
            store_core(store).execute("SELECT title FROM articles WHERE url=?", (url,)).fetchone()
        )
        related = (
            store_core(store)
            .execute("SELECT 1 FROM frontier WHERE url=?", (archive_url,))
            .fetchone()
        )
        self.assertIsNotNone(article)
        self.assertEqual(article["title"], "刷新后的旧标题")
        self.assertIsNone(related)
        store.close()

    async def test_requested_url_date_survives_redirect_to_undated_url(self) -> None:
        requested_url = "https://news.example.test/2026/0830/c1a2/page.htm"
        final_url = "https://news.example.test/article/latest.htm"
        html = """<html><body><article>
          <h1>重定向新闻</h1>
          <p>这是足够长的正文内容，用来验证请求地址中编码的日期在重定向后仍被保留。</p>
          <p>第二段正文确保页面得分可以达到索引阈值。</p>
        </article></body></html>"""
        crawler = self._crawler()

        async def fake_fetch(url: str, *, max_bytes: int | None = None) -> FetchResponse:
            return FetchResponse(
                requested_url=url,
                final_url=final_url,
                status=200,
                content_type="text/html",
                headers={"content-type": "text/html"},
                body=html.encode("utf-8"),
            )

        crawler.fetcher.fetch = fake_fetch
        await crawler._process(requested_url, "news", 1, "")
        await crawler.close()

        store = Store(self.db_path, self.data_dir)
        article = (
            store_core(store)
            .execute("SELECT published_at FROM articles WHERE url=?", (final_url,))
            .fetchone()
        )
        page = (
            store_core(store)
            .execute("SELECT published_at FROM pages WHERE url=?", (requested_url,))
            .fetchone()
        )
        self.assertIsNotNone(article)
        self.assertEqual(article["published_at"], "2026-08-30")
        self.assertEqual(page["published_at"], "2026-08-30")
        store.close()

    async def test_detail_publication_date_survives_a_conflicting_requested_url_date(self) -> None:
        cases = (
            (
                "https://news.example.test/2026/1125/c37721a760661/page.htm",
                "",
                "",
                '<div class="wl-post">发布时间：2026-07-13</div>',
                "",
                "材料物理",
                "2026-07-13",
            ),
            (
                "https://news.example.test/2026/1210/c37719a762221/page.htm",
                "https://news.example.test/article/redirected.htm",
                '<meta property="article:published_time" content="2026-12-07">',
                "",
                "",
                "电子信息",
                "2026-12-07",
            ),
            (
                "https://news.example.test/2026/0830/c1a2/page.htm",
                "https://news.example.test/article/lecture.htm",
                "",
                '<time class="post-meta-print" datetime="2026-09-21">9 月 21 日讲座</time>',
                "",
                "量子物理",
                "2026-08-30",
            ),
            (
                "https://news.example.test/2026/0903/c1a3/page.htm",
                "https://news.example.test/article/program.htm",
                "",
                "",
                "<p>2026年9月23日</p>",
                "高分子材料",
                "2026-09-03",
            ),
        )
        for requested, final, metadata, date_bar, footer, topic, expected in cases:
            final = final or requested
            html = f"""<html><head>{metadata}</head><body><article class="wl-detail">
              <h1 class="wl-detail-title">{topic}研究生学术论坛交流活动通知</h1>{date_bar}
              <p>为加强各学院之间的学术交流，学校组织{topic}研究生论坛，请同学们按通知要求参加。</p>
              <p>论坛将开放交流讨论，详细议程和地点安排见通知附件，请提前安排参会时间。</p>{footer}
            </article></body></html>""".encode()
            with self.subTest(requested=requested, final=final):
                crawler = self._crawler()

                async def fake_fetch(url: str, *, max_bytes: int | None = None) -> FetchResponse:
                    return FetchResponse(
                        requested_url=url,
                        final_url=final,
                        status=200,
                        content_type="text/html",
                        headers={"content-type": "text/html"},
                        body=html,
                    )

                crawler.fetcher.fetch = fake_fetch
                try:
                    await crawler._process(requested, "news", 1, "")
                    core = store_core(crawler.store)
                    article = core.execute(
                        "SELECT published_at FROM articles WHERE url=?", (final,)
                    ).fetchone()
                    page = core.execute(
                        "SELECT published_at FROM pages WHERE url=?", (requested,)
                    ).fetchone()
                    event = core.execute(
                        """SELECT json_extract(payload_json, '$.publishedAt') AS published_at
                           FROM sync_outbox WHERE entity_key=?""",
                        (f"news:{final}",),
                    ).fetchone()
                    self.assertEqual(article["published_at"], expected)
                    self.assertEqual(page["published_at"], expected)
                    self.assertEqual(event["published_at"], f"{expected}T00:00:00+08:00")
                finally:
                    await crawler.close()

    async def test_shell_listing_with_article_links_is_followed(self) -> None:
        # A listing with no text body keeps its low index score while its
        # article links make it eligible for discovery and future refresh.
        grad_source = SourceConfig(
            id="grad",
            name="研究生院示例",
            organization_level="university",
            seed_urls=["https://yz.sample.cn/"],
            allowed_hosts=["yz.sample.cn"],
        )
        store = Store(self.db_path, self.data_dir)
        store.add_source(grad_source)
        store.close()

        links_html = "".join(
            f"<a href='https://yz.sample.cn/info/1055/{1000 + index}.htm'>详情{index}</a>"
            for index in range(6)
        )
        html = f"<html><body><div class='list'><ul>{links_html}</ul></div></body></html>"
        crawler = self._crawler()
        crawler.sources["grad"] = grad_source
        crawler.configured_sources["grad"] = grad_source

        async def fake_fetch(url: str, *, max_bytes: int | None = None) -> FetchResponse:
            return FetchResponse(
                requested_url=url,
                final_url=url,
                status=200,
                content_type="text/html",
                headers={"content-type": "text/html"},
                body=html.encode("utf-8"),
            )

        crawler.fetcher.fetch = fake_fetch
        await crawler._process(
            "https://yz.sample.cn/column/181", "grad", 1, "https://yz.sample.cn/"
        )
        await crawler.close()

        store = Store(self.db_path, self.data_dir)
        page_row = (
            store_core(store)
            .execute(
                "SELECT page_kind, value_score FROM pages WHERE url=?",
                ("https://yz.sample.cn/column/181",),
            )
            .fetchone()
        )
        frontier = {
            row["url"]: row["status"]
            for row in store_core(store)
            .execute("SELECT url, status FROM frontier WHERE source_id='grad'")
            .fetchall()
        }
        store.close()

        self.assertIsNotNone(page_row)
        self.assertEqual(page_row["page_kind"], "news_listing")
        for index in range(6):
            article_url = f"https://yz.sample.cn/info/1055/{1000 + index}.htm"
            self.assertEqual(frontier.get(article_url), "pending")

    async def test_small_identical_bodies_across_hosts_are_not_duplicates(self) -> None:
        # Tiny stub pages (redirect placeholders, empty shells) collide by
        # digest across unrelated hosts; they must not suppress each other.
        stub_sources = [
            SourceConfig(
                id="sta",
                name="站点甲",
                organization_level="university",
                seed_urls=["https://a.sample.cn/"],
                allowed_hosts=["a.sample.cn"],
            ),
            SourceConfig(
                id="stb",
                name="站点乙",
                organization_level="university",
                seed_urls=["https://b.sample.cn/"],
                allowed_hosts=["b.sample.cn"],
            ),
        ]
        store = Store(self.db_path, self.data_dir)
        for stub_source in stub_sources:
            store.add_source(stub_source)
        store.close()

        html = (
            "<html><head><meta http-equiv='refresh' content='0;url=/main.htm'></head>"
            "<body>页面跳转中</body></html>"
        )
        crawler = self._crawler()
        for stub_source in stub_sources:
            crawler.sources[stub_source.id] = stub_source
            crawler.configured_sources[stub_source.id] = stub_source

        async def fake_fetch(url: str, *, max_bytes: int | None = None) -> FetchResponse:
            return FetchResponse(
                requested_url=url,
                final_url=url,
                status=200,
                content_type="text/html",
                headers={"content-type": "text/html"},
                body=html.encode("utf-8"),
            )

        crawler.fetcher.fetch = fake_fetch
        await crawler._process("https://a.sample.cn/", "sta", 0, "")
        await crawler._process("https://b.sample.cn/", "stb", 0, "")
        await crawler.close()

        store = Store(self.db_path, self.data_dir)
        rows = {
            row["url"]: row["duplicate_of"]
            for row in store_core(store).execute("SELECT url, duplicate_of FROM pages")
        }
        store.close()

        self.assertEqual(rows["https://a.sample.cn/"], "")
        self.assertEqual(rows["https://b.sample.cn/"], "")

    async def test_duplicate_page_still_contributes_outlinks(self) -> None:
        # A duplicate page is suppressed from the article index, but its
        # outlinks are still discovery evidence and must reach the frontier.
        dup_source = SourceConfig(
            id="dup",
            name="重复示例站",
            organization_level="university",
            seed_urls=["https://dup.sample.cn/"],
            allowed_hosts=["dup.sample.cn"],
        )
        keeper_url = "https://dup.sample.cn/info/1055/1001.htm"
        duplicate_url = "https://dup.sample.cn/info/1055/1002.htm"
        outlink = "https://dup.sample.cn/info/1055/2000.htm"
        padding = "相同正文填充段落，用来让页面体超过小页面判重下限。" * 100
        html = f"""<html><body><article>
          <h1>跨栏目重复新闻</h1>
          <p>{padding}</p>
          <a href='{outlink}'>相关阅读</a>
        </article></body></html>"""
        body = html.encode("utf-8")
        self.assertGreaterEqual(len(body), 2048)

        store = Store(self.db_path, self.data_dir)
        store.add_source(dup_source)
        store.save_page(
            PageDocument(
                requested_url=keeper_url,
                final_url=keeper_url,
                status=200,
                content_type="text/html",
                fetched_at="2026-08-01T00:00:00+08:00",
                title="跨栏目重复新闻",
                canonical_url=keeper_url,
                html=html,
                links=[outlink],
                images=[],
            ),
            "dup",
            1,
        )
        store.save_article(
            ArticleDocument(
                url=keeper_url,
                source_id="dup",
                title="跨栏目重复新闻",
                author="",
                published_at="",
                updated_at="",
                category="",
                summary="",
                body_html=f"<p>{padding}</p>",
                body_text=padding,
                body_markdown=padding,
                extraction_method="test",
                source_page_url=keeper_url,
            )
        )
        store.close()

        crawler = self._crawler()
        crawler.sources["dup"] = dup_source
        crawler.configured_sources["dup"] = dup_source

        async def fake_fetch(url: str, *, max_bytes: int | None = None) -> FetchResponse:
            return FetchResponse(
                requested_url=url,
                final_url=url,
                status=200,
                content_type="text/html",
                headers={"content-type": "text/html"},
                body=body,
            )

        crawler.fetcher.fetch = fake_fetch
        await crawler._process(duplicate_url, "dup", 1, "https://dup.sample.cn/column/2.htm")
        await crawler.close()

        store = Store(self.db_path, self.data_dir)
        page_row = (
            store_core(store)
            .execute("SELECT duplicate_of FROM pages WHERE url=?", (duplicate_url,))
            .fetchone()
        )
        keeper_article = (
            store_core(store)
            .execute("SELECT url FROM articles WHERE url=?", (keeper_url,))
            .fetchone()
        )
        duplicate_article = (
            store_core(store)
            .execute("SELECT url FROM articles WHERE url=?", (duplicate_url,))
            .fetchone()
        )
        frontier_row = (
            store_core(store)
            .execute("SELECT status FROM frontier WHERE url=?", (outlink,))
            .fetchone()
        )
        store.close()

        self.assertEqual(page_row["duplicate_of"], keeper_url)
        self.assertIsNotNone(keeper_article)
        self.assertIsNone(duplicate_article)
        self.assertIsNotNone(frontier_row)
        self.assertEqual(frontier_row["status"], "pending")

    def _dup_source(self) -> SourceConfig:
        return SourceConfig(
            id="dup",
            name="重复示例站",
            organization_level="university",
            seed_urls=["https://dup.sample.cn/"],
            allowed_hosts=["dup.sample.cn"],
        )

    def _article_html(self, column: str, body_text: str) -> str:
        return f"""<html><body><nav>{column}栏目导航，用来让两个栏目的原始页面字节不同。</nav>
          <article>
            <h1>栏目同文标题</h1>
            <p>{body_text}</p>
          </article>
        </body></html>"""

    async def _process_column_pages(self, pages: dict[str, str]) -> None:
        dup_source = self._dup_source()
        store = Store(self.db_path, self.data_dir)
        store.add_source(dup_source)
        store.close()

        crawler = self._crawler()
        crawler.sources["dup"] = dup_source
        crawler.configured_sources["dup"] = dup_source

        async def fake_fetch(url: str, *, max_bytes: int | None = None) -> FetchResponse:
            return FetchResponse(
                requested_url=url,
                final_url=url,
                status=200,
                content_type="text/html",
                headers={"content-type": "text/html"},
                body=pages[url].encode("utf-8"),
            )

        crawler.fetcher.fetch = fake_fetch
        for url in pages:
            await crawler._process(url, "dup", 1, "https://dup.sample.cn/column/1.htm")
        await crawler.close()

    async def test_same_body_articles_across_columns_are_deduplicated(self) -> None:
        # VSB sites republish the same article under several columns with
        # distinct URLs and page chrome; identical body text must collapse to
        # the first indexed copy.
        first_url = "https://dup.sample.cn/info/1055/1001.htm"
        second_url = "https://dup.sample.cn/info/1055/1002.htm"
        body_text = "跨栏目同文正文，用来验证按内容哈希去重。" * 20
        await self._process_column_pages(
            {
                first_url: self._article_html("甲", body_text),
                second_url: self._article_html("乙", body_text),
            }
        )

        store = Store(self.db_path, self.data_dir)
        articles = {row["url"] for row in store_core(store).execute("SELECT url FROM articles")}
        second_page = (
            store_core(store)
            .execute("SELECT duplicate_of FROM pages WHERE url=?", (second_url,))
            .fetchone()
        )
        store.close()

        self.assertEqual(articles, {first_url})
        self.assertEqual(second_page["duplicate_of"], first_url)

    async def test_different_body_articles_are_both_indexed(self) -> None:
        first_url = "https://dup.sample.cn/info/1055/1001.htm"
        second_url = "https://dup.sample.cn/info/1055/1002.htm"
        await self._process_column_pages(
            {
                first_url: self._article_html("甲", "第一篇文章的正文内容，足够长。" * 20),
                second_url: self._article_html("乙", "第二篇文章写着完全不同的内容。" * 20),
            }
        )

        store = Store(self.db_path, self.data_dir)
        articles = {row["url"] for row in store_core(store).execute("SELECT url FROM articles")}
        second_page = (
            store_core(store)
            .execute("SELECT duplicate_of FROM pages WHERE url=?", (second_url,))
            .fetchone()
        )
        store.close()

        self.assertEqual(articles, {first_url, second_url})
        self.assertEqual(second_page["duplicate_of"], "")

    async def test_short_identical_bodies_are_not_deduplicated(self) -> None:
        # Brief notices share boilerplate-heavy bodies; below the content
        # dedup floor they keep their own article rows.
        first_url = "https://dup.sample.cn/info/1055/1001.htm"
        second_url = "https://dup.sample.cn/info/1055/1002.htm"
        body_text = "简短通知正文，不足内容判重下限。"
        await self._process_column_pages(
            {
                first_url: self._article_html("甲", body_text),
                second_url: self._article_html("乙", body_text),
            }
        )

        store = Store(self.db_path, self.data_dir)
        articles = {row["url"] for row in store_core(store).execute("SELECT url FROM articles")}
        second_page = (
            store_core(store)
            .execute("SELECT duplicate_of FROM pages WHERE url=?", (second_url,))
            .fetchone()
        )
        store.close()

        self.assertEqual(articles, {first_url, second_url})
        self.assertEqual(second_page["duplicate_of"], "")

    async def test_process_resolves_duplicate_digest_once_per_page(self) -> None:
        # The body must exceed the small-page duplicate floor so the digest
        # lookup runs at all.
        padding = "查重填充段落，用来让页面体超过小页面判重下限。" * 100
        html = f"""<html><body><article>
          <h1>查重计数新闻</h1>
          <p>这是足够长的正文内容，用来验证每页只进行一次内容查重查询。</p>
          <p>{padding}</p>
        </article></body></html>"""
        crawler = self._crawler()

        async def fake_fetch(url: str, *, max_bytes: int | None = None) -> FetchResponse:
            return FetchResponse(
                requested_url=url,
                final_url=url,
                status=200,
                content_type="text/html",
                headers={"content-type": "text/html"},
                body=html.encode("utf-8"),
            )

        crawler.fetcher.fetch = fake_fetch
        calls = 0
        original = crawler.store.duplicate_page_url

        def counting(*args, **kwargs):
            nonlocal calls
            calls += 1
            return original(*args, **kwargs)

        crawler.store.duplicate_page_url = counting
        await crawler._process("https://news.example.test/article/dup-count", "news", 0, "")
        await crawler.close()

        self.assertEqual(calls, 1)

    async def test_new_article_bundle_is_written_once(self) -> None:
        html = """<html><body><article>
          <h1>单次落盘新闻</h1>
          <p>这是足够长的正文内容，用来验证新文章的本地归档 bundle 只写入一次。</p>
          <p>第二段正文确保页面得分可以达到索引阈值。</p>
        </article></body></html>"""
        crawler = self._crawler()

        async def fake_fetch(url: str, *, max_bytes: int | None = None) -> FetchResponse:
            return FetchResponse(
                requested_url=url,
                final_url=url,
                status=200,
                content_type="text/html",
                headers={"content-type": "text/html"},
                body=html.encode("utf-8"),
            )

        crawler.fetcher.fetch = fake_fetch
        writes = 0
        original = crawler.store.write_article_bundle

        def counting(article, content_hash=None):
            nonlocal writes
            writes += 1
            return original(article, content_hash)

        crawler.store.write_article_bundle = counting
        await crawler._process("https://news.example.test/article/once", "news", 0, "")
        await crawler.close()

        store = Store(self.db_path, self.data_dir)
        article = (
            store_core(store)
            .execute(
                "SELECT url FROM articles WHERE url=?",
                ("https://news.example.test/article/once",),
            )
            .fetchone()
        )
        store.close()

        self.assertIsNotNone(article)
        self.assertEqual(writes, 1)

    async def test_normal_crawl_does_not_download_or_link_article_images(self) -> None:
        url = "https://news.example.test/article/shared-image"
        image_url = "https://news.example.test/img/shared.jpg"
        store = Store(self.db_path, self.data_dir)
        store.save_article(
            ArticleDocument(
                url="https://news.example.test/article/original",
                source_id="news",
                title="原始文章",
                author="",
                published_at="",
                updated_at="",
                category="",
                summary="",
                body_html="<p>正文</p>",
                body_text="正文",
                body_markdown="正文",
                extraction_method="test",
                source_page_url="https://news.example.test/article/original",
            )
        )
        store.save_media(
            ImageRef(url=image_url, alt="", title="", caption=""),
            b"shared-image-bytes",
            "image/jpeg",
            "https://news.example.test/article/original",
            "",
        )
        store.close()

        html = f"""<html><body><article>
          <h1>共享图片新闻</h1>
          <p>这是足够长的正文内容，用来验证已经下载过的共享图片不会被重复请求。</p>
          <p>第二段正文确保页面得分可以达到索引阈值。</p>
          <img src="{image_url}" />
        </article></body></html>"""
        crawler = self._crawler()
        fetched: list[str] = []

        async def fake_fetch(requested: str, *, max_bytes: int | None = None) -> FetchResponse:
            fetched.append(requested)
            return FetchResponse(
                requested_url=requested,
                final_url=requested,
                status=200,
                content_type="text/html",
                headers={"content-type": "text/html"},
                body=html.encode("utf-8"),
            )

        crawler.fetcher.fetch = fake_fetch
        await crawler._process(url, "news", 1, "")
        await crawler.close()

        store = Store(self.db_path, self.data_dir)
        link = (
            store_core(store)
            .execute(
                "SELECT local_path FROM article_media WHERE article_url=? AND image_url=?",
                (url, image_url),
            )
            .fetchone()
        )
        store.close()

        self.assertNotIn(image_url, fetched)
        self.assertIsNone(link)

    async def test_normal_crawl_does_not_consult_legacy_media_records(self) -> None:
        # Existing archival media remains available to the explicit
        # ``download-images`` command; the normal crawl only records source
        # URLs and never turns those rows into article sync objects.
        url = "https://news.example.test/article/legacy-image"
        image_url = "https://news.example.test/img/legacy.jpg"
        store = Store(self.db_path, self.data_dir)
        store.save_article(
            ArticleDocument(
                url="https://news.example.test/article/original",
                source_id="news",
                title="原始文章",
                author="",
                published_at="",
                updated_at="",
                category="",
                summary="",
                body_html="<p>正文</p>",
                body_text="正文",
                body_markdown="正文",
                extraction_method="test",
                source_page_url="https://news.example.test/article/original",
            )
        )
        store.save_media(
            ImageRef(url=image_url, alt="", title="", caption=""),
            b"legacy-image-bytes",
            "image/jpeg",
            "https://news.example.test/article/original",
            "",
        )
        store_core(store).execute("UPDATE media SET size=0 WHERE url=?", (image_url,))
        store_core(store).commit()
        store.close()

        html = f"""<html><body><article>
          <h1>旧记录图片新闻</h1>
          <p>这是足够长的正文内容，用来验证 size 未知的旧 ok 记录不会触发重复下载。</p>
          <p>第二段正文确保页面得分可以达到索引阈值。</p>
          <img src="{image_url}" />
        </article></body></html>"""
        crawler = self._crawler()
        fetched: list[str] = []

        async def fake_fetch(requested: str, *, max_bytes: int | None = None) -> FetchResponse:
            fetched.append(requested)
            return FetchResponse(
                requested_url=requested,
                final_url=requested,
                status=200,
                content_type="text/html",
                headers={"content-type": "text/html"},
                body=html.encode("utf-8"),
            )

        crawler.fetcher.fetch = fake_fetch
        await crawler._process(url, "news", 1, "")
        await crawler.close()

        self.assertNotIn(image_url, fetched)
        store = Store(self.db_path, self.data_dir)
        link = (
            store_core(store)
            .execute(
                "SELECT 1 FROM article_media WHERE article_url=? AND image_url=?",
                (url, image_url),
            )
            .fetchone()
        )
        store.close()
        self.assertIsNone(link)

    async def test_html_error_with_word_mime_is_a_failed_download(self) -> None:
        crawler = self._crawler()
        url = "https://news.example.test/files/notice.doc?e=.doc"

        async def fake_fetch(requested: str, *, max_bytes: int | None = None) -> FetchResponse:
            self.assertEqual(max_bytes, MAX_OBJECT_SIZE)
            return FetchResponse(
                requested_url=requested,
                final_url=requested,
                status=200,
                content_type="application/msword",
                headers={},
                body=b"<html><head><title>403 Forbidden</title></head><body>private</body>",
            )

        crawler.fetcher.fetch = fake_fetch
        try:
            await crawler._process(url, "news", 1, "https://news.example.test/notice")
            self.assertEqual(crawler.errors, 1)
            failure = crawler.failure_diagnostics.details[0]
            self.assertEqual(failure["kind"], "document_error_page")
            self.assertNotIn("private", str(failure))
            self.assertFalse(
                crawler.store.asset_paths_for_article("https://news.example.test/notice")
            )
            self.assertFalse(crawler.store.pending_article_assets())
        finally:
            await crawler.close()

    async def test_incremental_article_page_still_enqueues_document_attachments(self) -> None:
        url = "https://news.example.test/article/with-attachment"
        attachment = "https://news.example.test/files/notice.pdf"
        archive_link = "https://news.example.test/archive/old.htm"
        html = f"""<html><body><article>
          <h1>带附件的新文章</h1>
          <p>这是足够长的正文内容，用来验证增量模式下新文章的附件出链仍然会被抓取。</p>
          <p>第二段正文确保页面得分可以达到索引阈值。</p>
          <a href="{attachment}">附件</a>
          <a href="{archive_link}">历史归档</a>
        </article></body></html>"""
        crawler = self._crawler()
        crawler.options.incremental = True
        crawler.source_since = {"news": _parse_since("2020-01-01")}

        async def fake_fetch(requested: str, *, max_bytes: int | None = None) -> FetchResponse:
            return FetchResponse(
                requested_url=requested,
                final_url=requested,
                status=200,
                content_type="text/html",
                headers={"content-type": "text/html"},
                body=html.encode("utf-8"),
            )

        crawler.fetcher.fetch = fake_fetch
        await crawler._process(url, "news", 1, "")
        await crawler.close()

        store = Store(self.db_path, self.data_dir)
        rows = {
            row["url"]: row["status"]
            for row in store_core(store)
            .execute(
                "SELECT url, status FROM frontier WHERE url IN (?, ?)",
                (attachment, archive_link),
            )
            .fetchall()
        }
        store.close()

        self.assertEqual(rows.get(attachment), "pending")
        self.assertIsNone(rows.get(archive_link))


class ZHCRollingRefreshTests(unittest.IsolatedAsyncioTestCase):
    target = "https://zhc.ustc.edu.cn/2023/0505/c23177a601400/page.htm"
    listing = "https://zhc.ustc.edu.cn/xxgg_23177/list.htm"

    def setUp(self) -> None:
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.today = datetime.now(SHANGHAI).date()
        self.listing_day = self.today - timedelta(days=2)
        self.old_day = self.today - timedelta(days=60)
        self.source = SourceConfig(
            id="supplemental-zhc",
            name="资产与后勤保障处",
            organization_level="office",
            seed_urls=[self.listing],
            allowed_hosts=["zhc.ustc.edu.cn"],
        )

    def _crawler(self, *, since="") -> AsyncCrawler:
        crawler = AsyncCrawler(
            CrawlOptions(
                db_path=str(self.directory / "crawler.sqlite"),
                data_dir=str(self.directory / "data"),
                incremental=True,
                since=since,
            )
        )
        crawler.sources = {self.source.id: self.source}
        crawler.source_since = {self.source.id: _parse_since(self.today.isoformat())}
        self.addAsyncCleanup(crawler.close)
        return crawler

    def _capture_listing(
        self, crawler, day, *, access="public", depth=2, target=None, captured=None
    ):
        target = target or self.target
        html = f'''<div class="fr list"><ul><li class="cle"><a href="{target}">当前通知
            <div class="fr time">{day}</div></a></li></ul></div>'''
        crawler.store.save_page(
            PageDocument(
                requested_url=self.listing,
                final_url=self.listing,
                status=200,
                content_type="text/html; charset=utf-8",
                fetched_at=(captured or self.today).isoformat() + "T00:01:00+08:00",
                title="通知公告",
                canonical_url=self.listing,
                html=html,
                links=[target],
                images=[],
                page_kind="news_listing",
                access_mode=access,
            ),
            self.source.id,
            depth,
        )

    def _capture_old_article(self, crawler, target=None, *, fetched=None):
        target = target or self.target
        article = ArticleDocument(
            url=target,
            source_id=self.source.id,
            title="原有通知",
            author="",
            published_at=self.old_day.isoformat(),
            updated_at="",
            category="",
            summary="",
            body_html="<p>原有通知正文</p>",
            body_text="原有通知正文",
            body_markdown="原有通知正文",
            extraction_method="test",
            source_page_url=target,
        )
        store = crawler.store
        store.add_source(self.source)
        store.save_article(article)
        store.save_page(
            PageDocument(
                requested_url=target,
                final_url=target,
                status=200,
                content_type="text/html",
                fetched_at=(fetched or self.old_day).isoformat() + "T00:01:00+08:00",
                title=article.title,
                canonical_url=target,
                html=article.body_html,
                links=[],
                images=[],
                article=article,
                page_kind="news_article",
                access_mode="public",
                value_score=90,
                published_at=article.published_at,
            ),
            self.source.id,
            3,
        )
        store.enqueue(target, self.source.id, 3, self.listing)
        store.mark_filtered(target, "published 2023-05-05 is before incremental cutoff")

    def _serve_article(self, crawler, day, title="当前通知", *, unrelated_date="", body=None):
        if body is None:
            body = (
                "<p>这里是经过验证的新一期通知，正文与旧版明显不同，供师生查阅。</p>"
                "<p>新一期的具体业务时段和办理说明也已经更新。</p>"
            )

        async def fetch(url: str, *, max_bytes=None):
            self.assertEqual(url, self.target)
            html = f"""<html><head><title>{title}</title></head><body>{unrelated_date}
                <div class="cont"><div class="title"><span>{title}</span>
                <p class="time">发布时间：{day}</p></div><div class="text"><div class="wp_articlecontent">
                {body}</div></div></div></body></html>"""
            return FetchResponse(
                requested_url=url,
                final_url=url,
                status=200,
                content_type="text/html",
                headers={"content-type": "text/html"},
                body=html.encode(),
            )

        crawler.fetcher.fetch = fetch

    async def test_rolling_refresh_resumes_and_keeps_verified_article_date(self) -> None:
        first = self._crawler()
        self._capture_old_article(first)
        self._capture_listing(first, self.listing_day)
        await first._enqueue(self.target, self.source, 3, self.listing)
        self.assertEqual([row["url"] for row in first.store.pending()], [self.target])

        resumed = self._crawler()
        await resumed._seed_queue()
        item = resumed.queue.get_nowait()
        self._serve_article(
            resumed,
            self.listing_day,
            body=f'<p>新一期通知：调剂记录已更新。</p><p>2015-04-13 <a href="{self.target}">旧记录</a></p>',
        )
        await resumed._process(*item[2:])
        row = (
            store_core(resumed.store)
            .execute("SELECT published_at,body_text FROM articles WHERE url=?", (self.target,))
            .fetchone()
        )
        self.assertEqual(row["published_at"], self.listing_day.isoformat())
        self.assertIn("新一期通知", row["body_text"])
        self.assertEqual(resumed.store.article_hint(self.target), self.listing_day.isoformat())

    async def test_rolling_refresh_still_obeys_since_and_listing_provenance(self) -> None:
        for since, day, access, depth in (
            (self.today.isoformat(), self.listing_day, "public", 2),
            ("", self.listing_day, "unknown", 2),
            ("", self.listing_day, "public", 4),
            ("", self.old_day, "public", 2),
            ("", self.today + timedelta(days=1), "public", 2),
            ("", "", "public", 2),
        ):
            with self.subTest(since=since, day=day, access=access, depth=depth):
                crawler = self._crawler(since=since)
                self._capture_old_article(crawler)
                self._capture_listing(crawler, day, access=access, depth=depth)
                crawler.store.save_article_hint(self.target, self.today.isoformat(), self.listing)
                await crawler._enqueue(self.target, self.source, 3, self.listing)
                self.assertTrue(crawler.queue.empty())
                self.assertEqual(crawler.store.pending(), [])

    async def test_rolling_refresh_accepts_older_pdf_only_notice_from_a_recent_capture(
        self,
    ) -> None:
        crawler = self._crawler()
        day = self.today - timedelta(days=45)
        self._capture_old_article(crawler)
        self._capture_listing(crawler, day, captured=self.today - timedelta(days=1))
        await crawler._enqueue(self.target, self.source, 3, self.listing)
        self.assertEqual(crawler.store.zhc_refresh_day(self.target), day)
        pdf_path = "/_upload/article/files/01/23/abcd/notice.pdf"
        pdf_url = "https://zhc.ustc.edu.cn" + pdf_path
        player = (
            '<p><span class="wp_pdf_player" sudyplayer="wp_pdf_player" '
            f'pdfsrc="{pdf_path}" sudyfile-attr="通知.pdf" style="display:block;"></span></p>'
        )
        self._serve_article(crawler, day, body=player)
        await crawler._process(*crawler.queue.get_nowait()[2:])

        store = store_core(crawler.store)
        saved = store.execute(
            "SELECT published_at,body_text,body_markdown FROM articles WHERE url=?", (self.target,)
        ).fetchone()
        self.assertEqual(saved["published_at"], day.isoformat())
        self.assertEqual(saved["body_text"], "")
        self.assertIn(f"]({pdf_url})", saved["body_markdown"])
        self.assertEqual(crawler.queue.get_nowait()[2], pdf_url)
        self.assertEqual(store.execute("SELECT count(*) FROM sync_outbox").fetchone()[0], 1)

    async def test_rolling_refresh_checks_listing_capture_age_and_prior_fetch(self) -> None:
        day = self.today - timedelta(days=45)
        for captured, fetched in (
            (self.today - timedelta(days=31), self.old_day),
            (self.today + timedelta(days=1), self.old_day),
            (day - timedelta(days=1), self.old_day),
            (self.today, day),
        ):
            with self.subTest(captured=captured, fetched=fetched):
                crawler = self._crawler()
                self._capture_old_article(crawler, fetched=fetched)
                self._capture_listing(crawler, day, captured=captured)
                await crawler._enqueue(self.target, self.source, 3, self.listing)
                self.assertTrue(crawler.queue.empty())

    async def test_resumed_rolling_refresh_keeps_its_guard_when_the_evidence_disappears(
        self,
    ) -> None:
        path_date = self.today - timedelta(days=5)
        target = f"https://zhc.ustc.edu.cn/{path_date:%Y/%m%d}/c23177a601400/page.htm"
        crawler = self._crawler()
        crawler.source_since[self.source.id] = _parse_since(path_date.isoformat())
        self._capture_old_article(crawler, target)
        self._capture_listing(crawler, self.listing_day, target=target)
        await crawler._enqueue(target, self.source, 3, self.listing)
        self.assertEqual(crawler.store.zhc_refresh_day(target), self.listing_day)
        self.assertEqual(crawler.queue.get_nowait()[2], target)
        self._capture_listing(crawler, "", target=target)

        resumed = self._crawler()
        resumed.source_since[self.source.id] = crawler.source_since[self.source.id]
        await resumed._seed_queue()
        self.assertTrue(resumed.queue.empty())
        self.assertEqual(resumed.store.zhc_refresh_day(target), self.listing_day)
        self.assertEqual(resumed.store.pending(), [])
        await resumed._enqueue(target, self.source, 3, self.listing, self.today.isoformat())
        self.assertTrue(resumed.queue.empty())

    async def test_seed_pins_a_legacy_pending_rolling_refresh_before_budget_check(self) -> None:
        path_date = self.today - timedelta(days=5)
        target = f"https://zhc.ustc.edu.cn/{path_date:%Y/%m%d}/c23177a601400/page.htm"
        crawler = self._crawler()
        crawler.source_since[self.source.id] = _parse_since(path_date.isoformat())
        self._capture_old_article(crawler, target)
        crawler.store.enqueue(target, self.source.id, 3, self.listing, revive_current=True)
        self.assertIsNone(crawler.store.zhc_refresh_day(target))
        self._capture_listing(crawler, self.listing_day, target=target)
        await crawler._seed_queue()
        self.assertEqual(crawler.store.zhc_refresh_day(target), self.listing_day)

        crawler.options.max_pages = crawler.processed = 1
        with patch.object(crawler.fetcher, "fetch") as fetch:
            await crawler._process(*crawler.queue.get_nowait()[2:])
            fetch.assert_not_called()
        self.assertEqual(len(crawler.store.pending()), 1)

        self._capture_listing(crawler, "", target=target)
        resumed = self._crawler()
        resumed.source_since[self.source.id] = crawler.source_since[self.source.id]
        await resumed._seed_queue()
        self.assertTrue(resumed.queue.empty())
        self.assertEqual(resumed.store.zhc_refresh_day(target), self.listing_day)

    async def test_failed_rolling_article_transaction_does_not_consume_the_listing_date(
        self,
    ) -> None:
        crawler = self._crawler()
        self._capture_old_article(crawler)
        self._capture_listing(crawler, self.listing_day)
        await crawler._enqueue(self.target, self.source, 3, self.listing)
        self._serve_article(crawler, self.listing_day)
        with patch.object(
            crawler.store,
            "save_article_and_enqueue_for_sync",
            side_effect=RuntimeError("isolated article transaction failure"),
        ):
            worker = asyncio.create_task(crawler._worker())
            await crawler.queue.join()
            await crawler.queue.put(crawler._stop_item)
            await worker

        store = store_core(crawler.store)
        prior = store.execute(
            "SELECT published_at FROM pages WHERE url=?", (self.target,)
        ).fetchone()
        self.assertEqual(prior["published_at"], self.old_day.isoformat())
        self.assertEqual(crawler.store.zhc_refresh_day(self.target), self.listing_day)
        self.assertEqual(store.execute("SELECT count(*) FROM sync_outbox").fetchone()[0], 0)

        retry = self._crawler()
        await retry._enqueue(self.target, self.source, 3, self.listing)
        item = retry.queue.get_nowait()
        self._serve_article(retry, self.listing_day)
        await retry._process(*item[2:])
        store = store_core(retry.store)
        saved = store.execute(
            "SELECT a.published_at AS article_day, p.published_at AS page_day "
            "FROM articles a JOIN pages p USING(url) WHERE a.url=?",
            (self.target,),
        ).fetchone()
        self.assertEqual(
            (saved["article_day"], saved["page_day"]),
            (self.listing_day.isoformat(), self.listing_day.isoformat()),
        )
        self.assertEqual(store.execute("SELECT count(*) FROM sync_outbox").fetchone()[0], 1)
        self.assertIsNone(retry.store.zhc_refresh_day(self.target))

    async def test_failed_rolling_page_capture_retries_without_repeating_the_event(self) -> None:
        crawler = self._crawler()
        self._capture_old_article(crawler)
        self._capture_listing(crawler, self.listing_day)
        await crawler._enqueue(self.target, self.source, 3, self.listing)
        self._serve_article(crawler, self.listing_day)
        with patch.object(
            crawler.store, "save_page", side_effect=OSError("isolated capture error")
        ):
            worker = asyncio.create_task(crawler._worker())
            await crawler.queue.join()
            await crawler.queue.put(crawler._stop_item)
            await worker

        store = store_core(crawler.store)
        self.assertEqual(store.execute("SELECT count(*) FROM sync_outbox").fetchone()[0], 1)
        self.assertEqual(crawler.store.zhc_refresh_day(self.target), self.listing_day)

        retry = self._crawler()
        await retry._enqueue(self.target, self.source, 3, self.listing)
        self._serve_article(retry, self.listing_day)
        await retry._process(*retry.queue.get_nowait()[2:])
        store = store_core(retry.store)
        saved = store.execute(
            "SELECT published_at FROM pages WHERE url=?", (self.target,)
        ).fetchone()
        self.assertEqual(saved["published_at"], self.listing_day.isoformat())
        self.assertEqual(store.execute("SELECT count(*) FROM sync_outbox").fetchone()[0], 1)
        self.assertIsNone(retry.store.zhc_refresh_day(self.target))

    async def test_rolling_refresh_requires_the_title_from_the_same_listing_row(self) -> None:
        crawler = self._crawler()
        self._capture_old_article(crawler)
        self._capture_listing(crawler, self.listing_day)
        await crawler._enqueue(self.target, self.source, 3, self.listing)
        item = crawler.queue.get_nowait()
        self._serve_article(crawler, self.listing_day, title="另一期通知")
        await crawler._process(*item[2:])
        row = (
            store_core(crawler.store)
            .execute("SELECT title,published_at FROM articles WHERE url=?", (self.target,))
            .fetchone()
        )
        self.assertEqual(
            (row["title"], row["published_at"]), ("原有通知", self.old_day.isoformat())
        )

    async def test_rolling_refresh_leaves_uncorroborated_detail_unchanged_and_does_not_repeat(
        self,
    ) -> None:
        crawler = self._crawler()
        self._capture_old_article(crawler)
        self._capture_listing(crawler, self.listing_day)
        await crawler._enqueue(self.target, self.source, 3, self.listing)
        item = crawler.queue.get_nowait()
        self._serve_article(
            crawler,
            self.old_day,
            unrelated_date=f'<aside><p class="time">发布时间：{self.listing_day}</p></aside>',
        )
        await crawler._process(*item[2:])
        row = (
            store_core(crawler.store)
            .execute("SELECT published_at,body_text FROM articles WHERE url=?", (self.target,))
            .fetchone()
        )
        self.assertEqual(
            (row["published_at"], row["body_text"]), (self.old_day.isoformat(), "原有通知正文")
        )

        again = self._crawler()
        await again._enqueue(self.target, self.source, 3, self.listing)
        self.assertTrue(again.queue.empty())


class WorkerLifecycleTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.temp_dir = TemporaryDirectory()
        root = Path(self.temp_dir.name)
        self.data_dir = root / "data"
        self.db_path = self.data_dir / "crawler.sqlite"
        store = Store(self.db_path, self.data_dir)
        store.add_source(
            SourceConfig(
                id="news",
                name="测试新闻",
                organization_level="university",
                seed_urls=["https://news.example.test/"],
                allowed_hosts=["news.example.test"],
            )
        )
        store.close()

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def _crawler(self, concurrency: int = 4) -> AsyncCrawler:
        crawler = AsyncCrawler(
            CrawlOptions(
                db_path=str(self.db_path),
                data_dir=str(self.data_dir),
                concurrency=concurrency,
            )
        )
        crawler.prepare = lambda: None  # keep the worker lifecycle tests offline
        crawler.store.start_sync_run(crawler.sync_run_id, mode="full")
        crawler.sync_run_started = True

        async def _no_seed() -> None:
            return None

        crawler._seed_queue = _no_seed
        return crawler

    async def test_workers_process_queue_concurrently(self) -> None:
        crawler = self._crawler(concurrency=4)
        in_flight = 0
        peak = 0
        done: list[str] = []

        async def fake_process(url: str, source_id: str, depth: int, parent: str) -> None:
            nonlocal in_flight, peak
            in_flight += 1
            peak = max(peak, in_flight)
            await asyncio.sleep(0.05)
            done.append(url)
            in_flight -= 1

        crawler._process = fake_process
        for index in range(8):
            await crawler.queue.put(
                (0, index + 1, f"https://news.example.test/{index}", "news", 0, "")
            )

        await crawler.run()
        await crawler.close()

        self.assertEqual(len(done), 8)
        self.assertGreaterEqual(peak, 2)

    async def test_workers_survive_idle_gap_for_late_enqueued_items(self) -> None:
        crawler = self._crawler(concurrency=4)
        in_flight = 0
        peak = 0

        async def fake_process(url: str, source_id: str, depth: int, parent: str) -> None:
            nonlocal in_flight, peak
            in_flight += 1
            peak = max(peak, in_flight)
            if url.endswith("/first"):
                # A slow page that discovers new links after the old one
                # second idle timeout: sibling workers must still be alive
                # to pick the late items up concurrently.
                await asyncio.sleep(1.3)
                for index in range(3):
                    await crawler.queue.put(
                        (0, 10 + index, f"https://news.example.test/late{index}", "news", 0, "")
                    )
            else:
                await asyncio.sleep(0.2)
            in_flight -= 1

        crawler._process = fake_process
        await crawler.queue.put((0, 1, "https://news.example.test/first", "news", 0, ""))

        await crawler.run()
        await crawler.close()

        self.assertGreaterEqual(peak, 2)

    async def test_cancel_marks_sync_run_interrupted(self) -> None:
        crawler = self._crawler(concurrency=1)

        async def blocking_process(url: str, source_id: str, depth: int, parent: str) -> None:
            await asyncio.sleep(30)

        crawler._process = blocking_process
        await crawler.queue.put((0, 1, "https://news.example.test/stuck", "news", 0, ""))

        task = asyncio.create_task(crawler.run())
        await asyncio.sleep(0.1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

        store = Store(self.db_path, self.data_dir)
        row = (
            store_core(store)
            .execute("SELECT status FROM sync_runs WHERE id=?", (crawler.sync_run_id,))
            .fetchone()
        )
        store.close()
        await crawler.close()

        self.assertEqual(row["status"], "interrupted")


class SeedRevivalTests(unittest.IsolatedAsyncioTestCase):
    async def test_prepare_revives_errored_seed_below_attempt_cap(self) -> None:
        # nercslip's seed once answered 404 and stayed as an error row, so the
        # whole source went dark (that source has since been removed; mcip
        # stands in as the supplemental fixture).  Every run must retry an
        # errored seed until the attempt cap, but no further.
        temp_dir = TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        root = Path(temp_dir.name)
        retry_seed = "https://mcip.ustc.edu.cn/main.htm"
        capped_seed = "https://yz1.ustc.edu.cn/"
        store = Store(root / "crawler.sqlite", root / "data")
        for source_id, seed, host in (
            ("supplemental-mcip", retry_seed, "mcip.ustc.edu.cn"),
            ("supplemental-yz1", capped_seed, "yz1.ustc.edu.cn"),
        ):
            store.add_source(
                SourceConfig(
                    id=source_id,
                    name=source_id,
                    organization_level="research",
                    seed_urls=[seed],
                    allowed_hosts=[host],
                    discovery_only=True,
                )
            )
        store.enqueue(retry_seed, "supplemental-mcip", 0, "", 500)
        store.enqueue(capped_seed, "supplemental-yz1", 0, "", 500)
        store_core(store).execute(
            "UPDATE frontier SET status='error', attempts=1, last_error='http 404' WHERE url=?",
            (retry_seed,),
        )
        store_core(store).execute(
            "UPDATE frontier SET status='error', attempts=5, last_error='http 404' WHERE url=?",
            (capped_seed,),
        )
        store_core(store).commit()
        store.close()

        crawler = AsyncCrawler(
            CrawlOptions(
                db_path=str(root / "crawler.sqlite"),
                data_dir=str(root / "data"),
                include_supplemental=True,
            )
        )
        crawler.prepare()
        statuses = {
            row["url"]: row["status"]
            for row in store_core(crawler.store)
            .execute(
                "SELECT url, status FROM frontier WHERE url IN (?, ?)",
                (retry_seed, capped_seed),
            )
            .fetchall()
        }
        await crawler.close()

        self.assertEqual(statuses[retry_seed], "pending")
        self.assertEqual(statuses[capped_seed], "error")


if __name__ == "__main__":
    unittest.main()
