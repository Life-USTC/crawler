import json
import threading
import unittest
from contextlib import closing
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import urlopen

from bs4 import BeautifulSoup
from sqlalchemy import event

from tests.support import store_core
from ustc_crawler.models import SourceConfig
from ustc_crawler.store import Store
from ustc_crawler.web import DashboardHTTPServer, DashboardStore, _safe_article_html, render_article


class DashboardTests(unittest.TestCase):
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
        today = date.today().isoformat()
        store_core(store).execute(
            """
            INSERT INTO pages(
              url,source_id,final_url,status,content_type,fetched_at,depth,discovered_from,
              sha256,raw_path,title,canonical_url,error,blocked_by_robots,page_kind,access_mode,
              value_score,value_tier,score_reasons,published_at,duplicate_of
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                "https://news.example.test/article/1",
                "news",
                "https://news.example.test/article/1",
                200,
                "text/html",
                today,
                0,
                "",
                "hash",
                "data/pages/hash.html",
                "测试新闻",
                "https://news.example.test/article/1",
                "",
                0,
                "news_article",
                "public",
                100,
                "full_index",
                "[]",
                today,
                "",
            ),
        )
        store_core(store).execute(
            """
            INSERT INTO articles(
              url,source_id,title,author,published_at,updated_at,category,summary,body_html,
              body_text,body_markdown,extraction_method,source_page_url,raw_json,content_hash,
              first_seen,last_seen
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                "https://news.example.test/article/1",
                "news",
                "测试新闻",
                "记者",
                today,
                "",
                "通知",
                "摘要",
                "<p>正文</p>",
                "正文内容",
                "正文内容",
                "test",
                "https://news.example.test/article/1",
                "{}",
                "article-hash",
                today,
                today,
            ),
        )
        store_core(store).execute(
            """
            INSERT INTO articles(
              url,source_id,title,author,published_at,updated_at,category,summary,body_html,
              body_text,body_markdown,extraction_method,source_page_url,raw_json,content_hash,
              first_seen,last_seen
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                "https://news.example.test/article/duplicate",
                "news",
                "重复新闻",
                "记者",
                today,
                "",
                "通知",
                "摘要",
                "<p>重复正文</p>",
                "重复正文内容",
                "重复正文内容",
                "test",
                "https://news.example.test/article/duplicate",
                "{}",
                "article-hash",
                today,
                today,
            ),
        )
        image_path = self.data_dir / "media" / "aa" / "image.png"
        image_path.parent.mkdir(parents=True)
        image_path.write_bytes(b"PNG")
        store_core(store).execute(
            "INSERT INTO media(url,article_url,source_page_url,local_path,mime_type,sha256,size,status,fetched_at) VALUES(?,?,?,?,?,?,?,?,?)",
            (
                "https://news.example.test/image.png",
                "https://news.example.test/article/1",
                "https://news.example.test/article/1",
                "data/media/aa/image.png",
                "image/png",
                "image-hash",
                3,
                "ok",
                today,
            ),
        )
        store_core(store).execute(
            "INSERT INTO article_media(article_url,image_url,local_path,alt,title,caption,created_at) VALUES(?,?,?,?,?,?,?)",
            (
                "https://news.example.test/article/1",
                "https://news.example.test/image.png",
                "data/media/aa/image.png",
                "配图",
                "",
                "",
                today,
            ),
        )
        asset_path = self.data_dir / "assets" / "aa" / "assignment.pdf"
        asset_path.parent.mkdir(parents=True)
        asset_path.write_bytes(b"PDF")
        store_core(store).execute(
            "INSERT INTO assets(url,source_url,local_path,mime_type,size,status,fetched_at,page_kind,access_mode,value_score,score_reasons) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                "https://news.example.test/assignment.pdf",
                "https://news.example.test/article/1",
                "data/assets/aa/assignment.pdf",
                "application/pdf",
                3,
                "ok",
                today,
                "document",
                "public",
                25,
                "[]",
            ),
        )
        store_core(store).commit()
        store.close()

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_queries_expose_summary_news_and_local_files(self) -> None:
        dashboard = DashboardStore(self.db_path, self.data_dir)
        summary = dashboard.summary()
        self.assertEqual(summary["sources"], 1)
        self.assertEqual(summary["news_indexable"], 1)
        self.assertEqual(summary["assets"], 1)
        self.assertEqual(dashboard.news()[0][0]["title"], "测试新闻")
        self.assertEqual(dashboard.news()[0][0]["publication_type"], "notice")
        self.assertEqual(dashboard.news()[1], 1)
        self.assertEqual(dashboard.news(publication_type="notice")[1], 1)
        self.assertEqual(dashboard.news(publication_type="news")[1], 0)
        self.assertEqual(len(dashboard.sources()), 1)
        self.assertEqual(
            dashboard.local_path("data/media/aa/image.png", "media"),
            self.data_dir / "media/aa/image.png",
        )
        self.assertIsNone(dashboard.local_path("../crawler.sqlite", "media"))

    def test_news_count_and_rows_share_one_archive_snapshot(self) -> None:
        with (
            closing(Store(self.db_path, self.data_dir)) as writer,
            closing(DashboardStore(self.db_path, self.data_dir)) as dashboard,
        ):
            # Publish a formerly duplicate article after the first read starts.
            @event.listens_for(dashboard.engine, "after_cursor_execute", once=True)
            def publish(*_args: object) -> None:
                store_core(writer).execute(
                    "UPDATE articles SET content_hash='revised' WHERE title='重复新闻'"
                )
                store_core(writer).commit()

            rows, total, _ = dashboard.news()
            self.assertEqual((total, len(rows)), (1, 1))
            rows, total, _ = dashboard.news()
            self.assertEqual((total, len(rows)), (2, 2))

    def test_news_filters_and_paginates_the_selected_duplicate(self) -> None:
        with closing(Store(self.db_path, self.data_dir)) as writer:
            db = store_core(writer)
            db.execute("UPDATE articles SET publication_type='news' WHERE title='重复新闻'")
            for suffix, digest in (("b", None), ("a", "")):
                db.execute(
                    """
                    INSERT INTO articles(url,source_id,title,body_text,content_hash,first_seen,last_seen)
                    VALUES (?, 'news', ?, ?, ?, '2026-01-01', '2026-01-01')
                    """,
                    (f"https://news.example.test/{suffix}", suffix, "科大" * 130, digest),
                )
            db.commit()

        with closing(DashboardStore(self.db_path, self.data_dir)) as dashboard:
            rows, total, page = dashboard.news(page_size=2)
            self.assertEqual((total, page), (3, 1))
            self.assertEqual([row["title"] for row in rows], ["测试新闻", "a"])
            self.assertEqual(rows[1]["excerpt"], "科大" * 120)
            self.assertIsNone(rows[1]["published_at"])
            self.assertNotIn("total", rows[0])
            rows, total, page = dashboard.news(page=2, page_size=2)
            self.assertEqual((total, page), (3, 2))
            self.assertEqual([row["title"] for row in rows], ["b"])
            self.assertEqual(dashboard.news(page=3, page_size=2), ([], 3, 3))
            self.assertEqual(dashboard.news(query_text="无匹配"), ([], 0, 1))

            # Search narrows candidates first. Type filtering follows winner selection.
            self.assertEqual(dashboard.news(publication_type="news")[1], 2)
            rows, total, _ = dashboard.news(query_text="重复", publication_type="news")
            self.assertEqual(total, 1)
            self.assertEqual(rows[0]["title"], "重复新闻")

    def test_publication_type_uses_section_metadata_without_broad_title_matches(self) -> None:
        store = Store(self.db_path, self.data_dir)
        today = date.today().isoformat()

        def add(url: str, title: str, page_kind: str, discovered_from: str = "") -> None:
            store_core(store).execute(
                """
                INSERT INTO pages(
                  url,source_id,final_url,status,content_type,fetched_at,depth,discovered_from,
                  sha256,raw_path,title,canonical_url,error,blocked_by_robots,page_kind,access_mode,
                  value_score,value_tier,score_reasons,published_at,duplicate_of
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    url,
                    "news",
                    url,
                    200,
                    "text/html",
                    today,
                    1,
                    discovered_from,
                    "hash",
                    "data/pages/hash.html",
                    title,
                    url,
                    "",
                    0,
                    page_kind,
                    "public",
                    100,
                    "full_index",
                    "[]",
                    today,
                    "",
                ),
            )
            store_core(store).execute(
                """
                INSERT INTO articles(
                  url,source_id,title,author,published_at,updated_at,category,summary,body_html,
                  body_text,body_markdown,extraction_method,source_page_url,raw_json,content_hash,
                  first_seen,last_seen
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    url,
                    "news",
                    title,
                    "",
                    today,
                    "",
                    "",
                    "",
                    "<p>正文</p>",
                    "正文",
                    "正文",
                    "test",
                    url,
                    "{}",
                    url,
                    today,
                    today,
                ),
            )

        add("https://news.example.test/item/award", "科学探索奖获奖名单出炉", "news_article")
        add("https://news.example.test/item/admission", "颁发首批录取通知书", "news_article")
        add(
            "https://news.example.test/item/section",
            "本周工作动态",
            "news_article",
            "https://news.example.test/tzgg/list.htm",
        )
        add("https://news.example.test/item/bus", "校园班车运行时刻表", "news_article")
        add("https://news.example.test/course/1", "课程资料", "course_resource")
        store_core(store).execute(
            "UPDATE articles SET published_at='' WHERE url='https://news.example.test/item/bus'"
        )
        store_core(store).commit()
        store.close()

        dashboard = DashboardStore(self.db_path, self.data_dir)
        all_rows, all_total, _ = dashboard.news(page_size=100)
        news_rows, news_total, _ = dashboard.news(publication_type="news", page_size=100)
        notice_rows, notice_total, _ = dashboard.news(publication_type="notice", page_size=100)
        self.assertEqual(all_total, news_total + notice_total)
        self.assertEqual(len(all_rows), all_total)
        self.assertEqual(news_total, 2)
        self.assertEqual(notice_total, 3)
        self.assertEqual(
            {row["title"] for row in news_rows},
            {"科学探索奖获奖名单出炉", "颁发首批录取通知书"},
        )
        self.assertEqual(
            {row["title"] for row in notice_rows},
            {"测试新闻", "本周工作动态", "校园班车运行时刻表"},
        )
        self.assertNotIn("课程资料", {row["title"] for row in news_rows + notice_rows})

    def test_discovery_only_articles_are_hidden_from_public_preview(self) -> None:
        store = Store(self.db_path, self.data_dir)
        store.add_source(
            SourceConfig(
                id="audit",
                name="补充发现审计",
                organization_level="university",
                seed_urls=["https://audit.example.test/"],
                allowed_hosts=["audit.example.test"],
                discovery_only=True,
            )
        )
        today = date.today().isoformat()
        store_core(store).execute(
            """
            INSERT INTO articles(
              url,source_id,title,author,published_at,updated_at,category,summary,body_html,
              body_text,body_markdown,extraction_method,source_page_url,raw_json,content_hash,
              first_seen,last_seen
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                "https://audit.example.test/notice/1",
                "audit",
                "不应公开的补充发现通知",
                "",
                today,
                "",
                "通知",
                "仅用于审计",
                "<p>审计正文</p>",
                "审计正文",
                "审计正文",
                "test",
                "",
                "{}",
                "audit-hash",
                today,
                today,
            ),
        )
        store_core(store).commit()
        store.close()

        dashboard = DashboardStore(self.db_path, self.data_dir)
        rows, total, _ = dashboard.news(page_size=100)
        self.assertEqual(total, 1)
        self.assertEqual({row["source_id"] for row in rows}, {"news"})
        self.assertEqual(dashboard.news(publication_type="news")[1], 0)
        self.assertEqual(dashboard.news(publication_type="notice")[1], 1)
        self.assertEqual(dashboard.news(query_text="不应公开")[1], 0)
        self.assertIsNone(dashboard.article("https://audit.example.test/notice/1"))
        self.assertIsNotNone(dashboard.article("https://news.example.test/article/1"))

        server = DashboardHTTPServer(("127.0.0.1", 0), dashboard)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        hidden_url = quote("https://audit.example.test/notice/1", safe="")
        try:
            with urlopen(f"{base}/api/news?type=notice") as response:
                payload = json.load(response)
                self.assertEqual(payload["total"], 1)
                self.assertNotIn("不应公开的补充发现通知", json.dumps(payload, ensure_ascii=False))
            for path in (f"/article?url={hidden_url}", f"/api/article?url={hidden_url}"):
                with self.assertRaises(HTTPError) as error:
                    urlopen(f"{base}{path}")
                self.assertEqual(error.exception.code, 404)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    def test_http_routes_render_html_and_json(self) -> None:
        server = DashboardHTTPServer(("127.0.0.1", 0), DashboardStore(self.db_path, self.data_dir))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            with urlopen(f"{base}/") as response:
                self.assertEqual(response.status, 200)
                self.assertIn("USTC Crawl Explorer", response.read().decode("utf-8"))
            with urlopen(f"{base}/api/summary") as response:
                payload = json.load(response)
                self.assertEqual(payload["pages"], 1)
            with urlopen(f"{base}/news?type=notice") as response:
                rendered = response.read().decode("utf-8")
                self.assertIn("仅通知", rendered)
                self.assertIn('<span class="tag notice">通知</span>', rendered)
                self.assertIn('<table class="news-table">', rendered)
                self.assertIn("<th>标题与摘要</th>", rendered)
                self.assertIn('<th class="source-column">来源与栏目</th>', rendered)
                self.assertIn('role="region" aria-label="新闻与通知结果" tabindex="0"', rendered)
                self.assertNotIn('class="news-list"', rendered)
            with urlopen(f"{base}/api/news?type=notice") as response:
                payload = json.load(response)
                self.assertEqual(payload["total"], 1)
                self.assertEqual(payload["items"][0]["publication_type"], "notice")
            url = quote("https://news.example.test/article/1", safe="")
            with urlopen(f"{base}/article?url={url}") as response:
                rendered = response.read().decode("utf-8")
                self.assertIn('<div class="article-body"><p>正文</p>', rendered)
                page = BeautifulSoup(rendered, "html.parser")
                self.assertEqual(
                    [h.get_text(strip=True) for h in page.find_all("h1")], ["测试新闻"]
                )
                link = page.select_one("article a[download]")
                self.assertIn("assignment.pdf", link.get_text())
                self.assertIn("3 B", link.get_text())
            with urlopen(base + link["href"]) as response:
                self.assertIn("attachment", response.headers["Content-Disposition"])
                self.assertEqual(response.read(), b"PDF")
            with urlopen(f"{base}/api/article?url={url}") as response:
                payload = json.load(response)
                self.assertNotIn("attachments", payload)
                self.assertEqual(len(payload["images"]), 1)
            with urlopen(
                f"{base}/media?path={quote('data/media/aa/image.png', safe='')}"
            ) as response:
                self.assertEqual(response.read(), b"PNG")
            with urlopen(
                f"{base}/asset?path={quote('data/assets/aa/assignment.pdf', safe='')}"
            ) as response:
                self.assertEqual(response.read(), b"PDF")
                self.assertEqual(response.headers.get_filename(), "assignment.pdf")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    def test_local_downloads_follow_source_page_and_exclude_unavailable_files(self) -> None:
        url = "https://news.example.test/article/1"
        source = "https://news.example.test/original"
        store = Store(self.db_path, self.data_dir)
        db = store_core(store)
        filename = "春季 <安排>.pdf"
        path = "/files/" + quote(filename) + "?signature=unused"
        db.execute(
            "UPDATE articles SET source_page_url=?, body_html=? WHERE url=?",
            (source, f'<p><a href="{path}&amp;utm_source=list#page=2">开放安排</a></p>', url),
        )
        for name, owner in [
            (path, source),
            ("/missing.pdf", url),
            ("/failed.pdf", url),
            ("/restricted.pdf", source),
            ("/outside.pdf", source),
            ("/unrelated.pdf", "https://news.example.test/other"),
        ]:
            local = store.save_asset(
                url="https://news.example.test" + name,
                source_url=owner,
                body=name.encode(),
                mime_type="application/pdf",
            )
            if name == "/missing.pdf":
                local.unlink()
            elif name == "/failed.pdf":
                db.execute("UPDATE assets SET status='error' WHERE local_path=?", (str(local),))
            elif name == "/restricted.pdf":
                db.execute(
                    "UPDATE assets SET access_mode='login_required' WHERE local_path=?",
                    (str(local),),
                )
            elif name == "/outside.pdf":
                local.unlink()
                local.symlink_to(self.db_path)
        db.commit()
        store.close()
        dashboard = DashboardStore(self.db_path, self.data_dir)
        article = dashboard.article(url)
        rendered = render_article(article, dashboard.article_attachments(article))
        self.assertNotIn(str(self.data_dir), rendered)
        self.assertNotIn("signature=unused", rendered)
        page = BeautifulSoup(rendered, "html.parser")
        downloads = page.select(".attachments a[download]")
        self.assertEqual([item["download"] for item in downloads], ["assignment.pdf", filename])
        self.assertIn(filename, downloads[1].get_text())
        inline = page.select_one(".article-body a")
        self.assertEqual(inline["href"], downloads[1]["href"])
        self.assertEqual(inline["download"], filename)
        self.assertNotIn("target", inline.attrs)
        dashboard.close()

    def test_gallery_only_contains_images_absent_from_the_sanitized_body(self) -> None:
        dashboard = DashboardStore(self.db_path, self.data_dir)
        article = dashboard.article("https://news.example.test/article/1")
        article["body_html"] = (
            '<p><img src="/image.png?utm_source=list" alt="正文配图"></p>'
            '<template><img src="/extra.png"></template>'
        )
        article["images"].append(
            {
                "image_url": "https://news.example.test/extra.png",
                "local_path": "data/media/aa/extra.png",
                "alt": "更多配图",
            }
        )
        page = BeautifulSoup(render_article(article), "html.parser")
        self.assertEqual([img["alt"] for img in page.select(".article-body img")], ["正文配图"])
        self.assertEqual([img["alt"] for img in page.select(".image-grid img")], ["更多配图"])
        self.assertIsNone(page.select_one(".attachments"))
        dashboard.close()

    def test_reader_avoids_repeating_the_summary_when_it_is_the_body(self) -> None:
        article = {"title": "标题", "summary": "仅有摘要"}
        page = BeautifulSoup(render_article(article), "html.parser")
        self.assertEqual(page.select_one(".article-body").get_text(), "仅有摘要")
        self.assertIsNone(page.select_one(".article-summary"))
        article["body_html"] = "<h1>第一节</h1><p>另有正文</p>"
        page = BeautifulSoup(render_article(article), "html.parser")
        self.assertEqual(page.select_one(".article-summary").get_text(), "仅有摘要")
        self.assertEqual(page.select_one(".article-body h2").get_text(), "第一节")

    def test_sanitizer_handles_detached_descendants(self) -> None:
        rendered = _safe_article_html(
            {
                "url": "https://news.example.test/article/1",
                "body_html": "<script><span>drop me</span></script><p>keep me</p>",
                "images": [],
            }
        )
        self.assertEqual(rendered, "<p>keep me</p>")

    def test_sanitizer_unwraps_unsafe_href_schemes(self) -> None:
        rendered = _safe_article_html(
            {
                "url": "https://news.example.test/article/1",
                "body_html": (
                    "<p><a href='javascript:alert(1)'>点击</a>"
                    "<a href='https://[malformed/'>文件</a>"
                    "<a href='data:text/html,<script>1</script>'>下载</a></p>"
                ),
                "images": [],
            }
        )
        self.assertNotIn("javascript:", rendered)
        self.assertNotIn("data:text/html", rendered)
        self.assertNotIn("<a", rendered)
        self.assertIn("点击", rendered)
        self.assertIn("文件", rendered)
        self.assertIn("下载", rendered)

    def test_sanitizer_strips_event_handler_attributes(self) -> None:
        rendered = _safe_article_html(
            {
                "url": "https://news.example.test/article/1",
                "body_html": "<p onclick='evil()' onmouseover='evil()'>内容</p>",
                "images": [],
            }
        )
        self.assertNotIn("onclick", rendered)
        self.assertNotIn("onmouseover", rendered)
        self.assertIn("内容", rendered)

    def test_sanitizer_drops_image_without_local_copy(self) -> None:
        rendered = _safe_article_html(
            {
                "url": "https://news.example.test/article/1",
                "body_html": "<p>前文<img src='https://evil.example.test/x.png'>后文</p>",
                "images": [],
            }
        )
        self.assertNotIn("<img", rendered)
        self.assertIn("前文", rendered)
        self.assertIn("后文", rendered)

    def test_sanitizer_unwraps_non_whitelist_tags(self) -> None:
        rendered = _safe_article_html(
            {
                "url": "https://news.example.test/article/1",
                "body_html": "<p><marquee>滚动</marquee><font color='red'>红字</font></p>",
                "images": [],
            }
        )
        self.assertNotIn("marquee", rendered)
        self.assertNotIn("font", rendered)
        self.assertIn("滚动", rendered)
        self.assertIn("红字", rendered)

    def test_sanitizer_forces_anchor_target_and_rel(self) -> None:
        rendered = _safe_article_html(
            {
                "url": "https://news.example.test/article/1",
                "body_html": "<p><a href='/info/2/3.htm' rel='opener'>链接</a></p>",
                "images": [],
            }
        )
        self.assertIn('href="https://news.example.test/info/2/3.htm"', rendered)
        self.assertIn('target="_blank"', rendered)
        self.assertIn('rel="noreferrer"', rendered)
        self.assertNotIn("opener", rendered)


if __name__ == "__main__":
    unittest.main()
