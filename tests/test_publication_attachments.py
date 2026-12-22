import asyncio
import hashlib
import json
import struct
from contextlib import closing
from datetime import datetime, timedelta
from html import escape
from io import BytesIO
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile
from zlib import crc32

import httpx
import pytest
from markdown_it import MarkdownIt
from sqlalchemy import event, select

from tests.support import store_core
from ustc_crawler.canonicalize import (
    MAX_ARCHIVED_VIDEO_BYTES,
    document_download_error,
    document_download_file_error,
    download_media_type_file,
    normalize_url,
)
from ustc_crawler.crawl import AsyncCrawler, CrawlOptions, _is_xml, run_crawl
from ustc_crawler.db.models import Article, SyncOutbox
from ustc_crawler.extract import article_document_urls, extract_page
from ustc_crawler.http import Fetcher
from ustc_crawler.markdown import local_image_url
from ustc_crawler.models import FetchResponse, ImageRef, PageDocument
from ustc_crawler.routing import SMILE_SOURCE_ID, is_smile_word_form
from ustc_crawler.store import Store, article_bundle_path
from ustc_crawler.sync.models import MAX_OBJECT_SIZE
from ustc_crawler.sync.outbox import (
    IngestionOutbox,
    spool_article_objects,
    spool_file,
    spool_publication,
    wire_manifest,
)
from ustc_crawler.web import DashboardStore

ROOT = "https://news.example.test/"
URL = ROOT + "info/1001/23501.htm"
DOCUMENTS = {ROOT + "guide.pdf": b"%PDF-guide", ROOT + "schedule.pdf": b"%PDF-schedule"}


def _html(title="关于开放实验室参观报名的通知", urls=DOCUMENTS):
    links = "".join(f'<a href="{url}">附件</a>' for url in urls)
    return f"""<html><body><article><h1>{title}</h1>
        <p>实验中心定于本周举行开放日活动，欢迎同学报名。请大家按时到场并在活动结束后提交反馈。</p>
        <p>请下载附件中的报名指南与日程表并仔细阅读，确认个人信息和参观时段，遵守实验室相关规定。</p>
        {links}</article></body></html>"""


def _batch(store, name):
    return IngestionOutbox(store.database).build_batch(
        run_id="run", batch_id=name, producer_version="test", observed_at="2026-12-20"
    )


@pytest.mark.parametrize(
    ("mime", "path", "expected"),
    [
        ("application/xml", "sitemap", True),
        ("text/xml; charset=utf-8", "rss", True),
        ("application/rss+xml", "feed", True),
        ("application/atom+xml", "feed", True),
        ("application/rdf+xml", "feed", True),
        ("text/plain", "sitemap.xml", True),
        ("", "news.atom", True),
        ("application/xhtml+xml", "page.htm", False),
        ("image/svg+xml", "picture.svg", False),
        (
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            "a.docx",
            False,
        ),
        ("application/pdf; name=xml", "a.pdf", False),
    ],
)
def test_feed_detection_uses_the_media_type_and_discovery_paths(mime, path, expected):
    assert _is_xml(mime, ROOT + path) is expected


def test_office_downloads_and_redirects_reach_the_article_instead_of_feed_parsing(
    make_store, make_source_config
):
    store = make_store()
    source = make_source_config()
    office = "application/vnd.openxmlformats-officedocument."
    downloads = {
        ROOT + "guide.docx": (office + "wordprocessingml.document", b"PK\x03\x04word/"),
        ROOT + "schedule.xlsx": (office + "spreadsheetml.sheet", b"PK\x03\x04xl/"),
        ROOT + "slides.pptx": (office + "presentationml.presentation", b"PK\x03\x04ppt/"),
        ROOT + "deck.ppt%20": ("application/vnd.ms-powerpoint", b"\xd0\xcf\x11\xe0legacy"),
        ROOT + "guide.pdf": ("application/xml", b"%PDF-guide"),
    }
    redirects = {
        ROOT + "outside.docx": ("https://other.example.test/get", "application/zip", b"PK\x03\x04"),
        ROOT + "image.docx": (ROOT + "image", "image/png", b"\x89PNG\r\n\x1a\n"),
    }

    async def fetch(url, **kwargs):
        final = url
        if url.endswith("sitemap.xml"):
            mime, body = "application/xml", b"<urlset/>"
        elif url == URL:
            mime = "application/xhtml+xml"
            body = _html(urls=downloads.keys() | redirects.keys()).encode()
        elif url in redirects:
            final, mime, body = redirects[url]
        elif url in downloads:
            mime, body = downloads[url]
            if url.endswith(".xlsx"):
                final = ROOT + "serve?id=2"
        else:
            mime, body = "text/html", f'<a href="{URL}">实验室参观报名通知</a>'.encode()
        return FetchResponse(url, final, 200, mime, {"content-type": mime}, body)

    with patch("ustc_crawler.crawl.Fetcher.fetch", side_effect=fetch):
        result = _resume(store, source)
    assert result["errors"] == 0
    assert result["attachment_updates"] == 1
    assert store.page_snapshot(ROOT + "sitemap.xml")["page_kind"] == "sitemap"
    assert all(store.page_snapshot(url)["page_kind"] == "document" for url in downloads)
    batch = _batch(store, "office")
    assert batch and len(batch.items) == 1 and batch.items[0].canonical_url == URL
    assert {o.source_url: o.sha256 for o in batch.items[0].objects if o.kind == "asset"} == {
        url: hashlib.sha256(body).hexdigest() for url, (_, body) in downloads.items()
    }


def _captured_office_feed(
    store,
    url,
    body,
    *,
    content_type=None,
    final_url=None,
    source_id="news",
    access_mode="public",
    blocked_by_robots=False,
    page_kind="feed",
):
    return store.save_page(
        PageDocument(
            requested_url=url,
            final_url=final_url or url,
            status=200,
            content_type=content_type
            or "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            fetched_at="2026-12-19T14:05:56+08:00",
            title="sitemap/feed",
            canonical_url=final_url or url,
            html="legacy capture",
            links=[],
            images=[],
            raw_body=body,
            blocked_by_robots=blocked_by_robots,
            page_kind=page_kind,
            access_mode=access_mode,
            value_score=18,
            value_tier="audit_only",
            score_reasons=["discovery feed"],
            published_at="2026-12-19",
        ),
        source_id,
        2,
        URL,
    )


def _archived_word_package(text="<document/>", content_types="<Types/>", duplicate=False):
    stream = BytesIO()
    with ZipFile(stream, "w") as package:
        package.writestr("[Content_Types].xml", content_types)
        package.writestr("word/document.xml", text)
        if duplicate:
            package.writestr("word/document.xml", "<other/>")
    return stream.getvalue()


def test_asset_backfill_repairs_verified_office_feed_without_replacing_newer_assets(make_store):
    store = make_store()
    original = ROOT + "original.docx"
    migrated = ROOT + "partially-migrated.docx"
    existing = ROOT + "updated.docx"
    unlisted = ROOT + "unlisted.docx"
    body = _archived_word_package()
    raw = _captured_office_feed(store, original, body, final_url=ROOT + "captured.docx")
    _captured_office_feed(store, migrated, body)
    _captured_office_feed(store, existing, body)
    _captured_office_feed(store, unlisted, body)
    older_asset = store.save_asset(
        url=migrated,
        source_url=URL,
        body=body,
        mime_type="application/msword",
        value_score=18,
        score_reasons=["discovery feed"],
    )
    newer_bytes = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1updated Word document"
    newer_asset = store.save_asset(
        url=existing, source_url=URL, body=newer_bytes, mime_type="application/msword"
    )
    core = store_core(store)

    def snapshot(table, url):
        return dict(core.execute(f"SELECT * FROM {table} WHERE url=?", (url,)).fetchone())

    prior_page = snapshot("pages", original)
    prior_unlisted = snapshot("pages", unlisted)
    prior_migrated = snapshot("assets", migrated)
    prior_asset = snapshot("assets", existing)
    assert store.backfill_assets_from_pages(urls=set()) == {"scanned": 0, "saved": 0}
    candidates = {original, migrated, existing}
    assert store.backfill_assets_from_pages(urls=candidates) == {"scanned": 3, "saved": 1}
    page = snapshot("pages", original)
    changed = {"page_kind", "value_score", "value_tier", "score_reasons"}
    assert {k: page[k] for k in page if k not in changed} == {
        k: prior_page[k] for k in prior_page if k not in changed
    }
    assert page["page_kind"] == "document" and page["score_reasons"] != prior_page["score_reasons"]
    assert raw and raw.read_bytes() == body
    asset = snapshot("assets", original)
    assert asset["sha256"] == page["sha256"]
    assert Path(asset["local_path"]).read_bytes() == body
    assert (asset["value_score"], asset["score_reasons"]) == (
        page["value_score"],
        page["score_reasons"],
    )
    assert snapshot("pages", migrated)["page_kind"] == "document"
    expected_migrated = {
        **prior_migrated,
        "value_score": page["value_score"],
        "score_reasons": page["score_reasons"],
    }
    assert snapshot("assets", migrated) == expected_migrated
    assert older_asset and older_asset.read_bytes() == body
    assert snapshot("pages", existing)["page_kind"] == "document"
    assert snapshot("assets", existing) == prior_asset
    assert newer_asset and newer_asset.read_bytes() == newer_bytes
    assert store.backfill_assets_from_pages(urls=candidates) == {"scanned": 0, "saved": 0}
    assert snapshot("pages", original) == page and snapshot("assets", original) == asset
    assert snapshot("pages", unlisted) == prior_unlisted
    assert not core.execute("SELECT 1 FROM assets WHERE url=?", (unlisted,)).fetchone()


def test_asset_backfill_leaves_unverified_office_feeds_and_genuine_xml_untouched(
    make_store,
    make_source_config,
):
    store = make_store(
        [
            make_source_config(),
            make_source_config(id="discovery", discovery_only=True),
        ]
    )
    body = _archived_word_package()
    with pytest.warns(UserWarning, match="Duplicate name"):
        duplicate = _archived_word_package(duplicate=True)
    cases = [
        ("feed.docx", b"<rss />", {"content_type": "application/rss+xml"}),
        ("empty.docx", _archived_word_package(""), {}),
        ("empty-types.docx", _archived_word_package(content_types=""), {}),
        ("duplicate.docx", duplicate, {}),
        ("cut.docx", body[:-12], {}),
        ("bad-crc.docx", body.replace(b"<document/>", b"Xdocument/>", 1), {}),
        ("legacy.docx", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1old Word document", {}),
        ("redirect.docx", body, {"final_url": "https://other.example.test/document.docx"}),
        ("blocked.docx", body, {"blocked_by_robots": True}),
        ("gated.docx", body, {"access_mode": "auth_required"}),
        ("discovery.docx", body, {"source_id": "discovery"}),
    ]
    for filename, content, attributes in cases:
        _captured_office_feed(store, ROOT + filename, content, **attributes)
    mismatched = _captured_office_feed(
        store, ROOT + "mismatched.docx", _archived_word_package("<other/>")
    )
    assert mismatched
    mismatched.write_bytes(body)
    core = store_core(store)
    before = core.execute("SELECT * FROM pages ORDER BY url").fetchall()
    assert store.backfill_assets_from_pages() == {"scanned": 0, "saved": 0}
    assert core.execute("SELECT * FROM pages ORDER BY url").fetchall() == before
    assert not core.execute("SELECT * FROM assets").fetchall()


def test_asset_backfill_recovers_only_older_public_errors_by_requested_url(make_store):
    store = make_store()
    core = store_core(store)
    body = _archived_word_package()
    origin = ROOT + "资料/%E6%8C%87%E5%8D%97.docx?next=%2F报名"
    target = ROOT + "forms/报名须知.docx?version=2"
    cases = {
        origin: ("2026-12-19T06:05:56+00:00", "public", target, body),
        ROOT + "newer.docx": ("2026-12-19T06:05:57+00:00", "public", None, body),
        ROOT + "restricted.docx": ("2026-12-19T06:00:00+00:00", "auth_required", None, body),
        ROOT + "foreign.docx": (
            "2026-12-19T06:00:00+00:00",
            "public",
            "https://other.example.test/form.docx",
            body,
        ),
        ROOT + "empty.docx": ("2026-12-19T06:00:00+00:00", "public", None, b""),
    }
    for url, (captured_at, access, redirect, payload) in cases.items():
        _captured_office_feed(store, url, payload, final_url=redirect, page_kind="document")
        store.save_asset(
            url=url,
            source_url=URL,
            body=b"",
            mime_type="application/msword",
            access_mode=access,
            error="older failure",
        )
        core.execute("UPDATE assets SET fetched_at=? WHERE url=?", (captured_at, url))
    core.commit()

    def assets():
        return {row["url"]: row for row in core.execute("SELECT * FROM assets").fetchall()}

    before = assets()
    assert store.backfill_assets_from_pages(urls=set(cases)) == {"scanned": 1, "saved": 1}
    after = assets()
    recovered = after.pop(origin)
    before.pop(origin)
    assert after == before
    assert recovered["status"] == "ok"
    assert recovered["fetched_at"] == "2026-12-19T14:05:56+08:00"
    assert recovered["sha256"] == hashlib.sha256(body).hexdigest()
    assert Path(recovered["local_path"]).read_bytes() == body
    assert target not in after
    assert store.backfill_assets_from_pages(urls=set(cases)) == {"scanned": 0, "saved": 0}


def test_linked_shared_upload_is_downloaded_and_published_without_claiming_host_pages(
    make_store, make_source_config
):
    article_url = "https://ess.ustc.edu.cn/info/notice.htm"
    source = make_source_config(
        id="unit-ess-ustc-edu-cn",
        seed_urls=[article_url],
        allowed_hosts=["ess.ustc.edu.cn"],
    )
    store = make_store(source)
    shared_document = "https://wp.ustc.edu.cn/_upload/article/files/2026/notice.pdf"
    unsafe_redirect = "https://wp.ustc.edu.cn/_upload/article/files/2026/redirected.pdf"
    same_source_redirect = "https://wp.ustc.edu.cn/_upload/article/files/2026/same-source.pdf"
    robots_blocked = "https://wp.ustc.edu.cn/_upload/article/files/2026/robots-blocked.pdf"
    unrelated_path = "https://wp.ustc.edu.cn/private/other.pdf"
    unrelated_host = "https://outside.example.test/_upload/article/files/other.pdf"
    navigation_document = "https://wp.ustc.edu.cn/_upload/article/files/2026/navigation.pdf"
    fragment_document = "https://wp.ustc.edu.cn/_upload/article/files/2026/fragment.pdf#page=2"
    query_document = "https://wp.ustc.edu.cn/_upload/article/files/2026/query.pdf?download=1"
    encoded_document = "https://wp.ustc.edu.cn/_upload/article/files/2026/%252e%252e/encoded.pdf"
    html = f"""<html><body><article>
      <h1>Campus notice</h1>
      <p>This public notice contains enough text to be indexed and synced with its attachment.</p>
      <p>Its source remains the publishing unit while the static file uses a shared campus host.</p>
      <a href="{shared_document}">Notice attachment</a>
      <a href="{unsafe_redirect}">Redirect test</a>
      <a href="{same_source_redirect}">Same-source redirect test</a>
      <a href="{robots_blocked}">Robots test</a>
      <a href="{unrelated_path}">Unrelated path</a>
      <a href="{unrelated_host}">Unrelated host</a>
      <a href="{fragment_document}">Fragment attachment</a>
      <a href="{query_document}">Query attachment</a>
      <a href="{encoded_document}">Encoded attachment</a>
    </article><nav><a href="{navigation_document}">Navigation attachment</a></nav></body></html>"""
    document_bytes = b"%PDF-shared-upload"
    fetched = []

    async def fake_fetch(url, *, max_bytes=None):
        fetched.append((url, max_bytes))
        if url.endswith("sitemap.xml"):
            return FetchResponse(url, url, 200, "application/xml", {}, b"<urlset/>")
        if url == article_url:
            return FetchResponse(url, url, 200, "text/html", {}, html.encode())
        if url == shared_document:
            return FetchResponse(url, url, 200, "application/pdf", {}, document_bytes)
        if url == unsafe_redirect:
            return FetchResponse(
                url,
                "https://outside.example.test/redirected.pdf",
                200,
                "application/pdf",
                {},
                b"%PDF-must-not-be-accepted",
            )
        if url == same_source_redirect:
            return FetchResponse(
                url,
                "https://ess.ustc.edu.cn/files/redirected.pdf",
                200,
                "application/pdf",
                {},
                b"%PDF-must-not-be-accepted-either",
            )
        if url == robots_blocked:
            return FetchResponse(
                url,
                url,
                0,
                "",
                {},
                b"",
                error="robots disallowed",
                blocked_by_robots=True,
            )
        raise AssertionError("unexpected target was fetched")

    options = CrawlOptions(db_path=str(store.db_path), data_dir=str(store.data_dir), concurrency=1)
    with (
        patch("ustc_crawler.crawl.load_config", return_value=([source], "")),
        patch("ustc_crawler.crawl.Fetcher.fetch", side_effect=fake_fetch),
    ):
        result = run_crawl(options)

    assert result["errors"] == 3, (fetched, result)
    assert {url for url, _ in fetched} == {
        article_url,
        "https://ess.ustc.edu.cn/sitemap.xml",
        "https://ess.ustc.edu.cn/wp-sitemap.xml",
        shared_document,
        unsafe_redirect,
        same_source_redirect,
        robots_blocked,
    }
    assert all(
        limit == MAX_OBJECT_SIZE
        for url, limit in fetched
        if url in {shared_document, unsafe_redirect, same_source_redirect, robots_blocked}
    )
    assets = store.asset_paths_for_article(article_url)
    assert set(assets) == {shared_document}
    assert assets[shared_document][1] == "application/pdf"
    article = store.sync_article_page(source_ids={source.id})[0]
    assert all(
        url in article.body_markdown
        for url in (
            shared_document,
            unsafe_redirect,
            same_source_redirect,
            robots_blocked,
            unrelated_path,
            unrelated_host,
            query_document,
            encoded_document,
        )
    )
    assert fragment_document in article.body_html
    (published,) = _batch(store, "shared-upload").items
    assert published.source_id == source.id
    assert {obj.source_url for obj in published.objects if obj.kind == "asset"} == {shared_document}


def _smile_form(number):
    return f"https://xgyth.ustc.edu.cn/usp/home/uploadfile/{1:018d}/{number:018d}.docx"


def _docx(label):
    stream = BytesIO()
    with ZipFile(stream, "w") as package:
        package.writestr("[Content_Types].xml", "<Types/>")
        package.writestr("word/document.xml", f"<document>{label}</document>")
    return stream.getvalue()


def test_smile_word_forms_require_public_literal_article_anchors():
    page_url = "https://smile.ustc.edu.cn/index/detail/123"
    direct = _smile_form(1)
    http = direct.replace("https:", "http:", 1)
    query = _smile_form(2) + "?utm_source=download"
    plain = _smile_form(3)
    hidden = _smile_form(4)
    footer = _smile_form(5)
    html = _html(urls=[]).replace(
        "</article>",
        f'<p><a href="{http}">点击下载</a><a href="{query}">其他下载</a>{plain}</p>'
        f'<p hidden><a href="{hidden}">隐藏链接</a></p>'
        f'</article><footer><a href="{footer}">导航链接</a></footer>',
    )
    article = extract_page(page_url, html, source_id=SMILE_SOURCE_ID).article
    assert article
    assert http in article.body_html
    assert f"[点击下载]({direct})" in article.body_markdown
    candidates = {direct, normalize_url(query), plain, hidden, footer}
    assert not article_document_urls(article, candidates, page_html=html)
    assert article_document_urls(
        article, candidates, page_html=html, allow_smile_word_forms=True
    ) == {direct}
    article.source_id = "other"
    assert not article_document_urls(article, candidates, allow_smile_word_forms=True)
    article.source_id = SMILE_SOURCE_ID
    article.source_page_url = "https://unrelated.example/article"
    assert not article_document_urls(article, candidates, allow_smile_word_forms=True)
    assert not is_smile_word_form(http)
    assert is_smile_word_form(http, allow_http=True)
    assert not is_smile_word_form(query, allow_http=True)


def test_smile_word_forms_archive_anonymous_https_and_rebuild_from_public_links(
    make_store, make_source_config
):
    base = "https://smile.ustc.edu.cn/"
    first_page, second_page, private_page = (
        base + f"index/detail/{number}" for number in (11, 12, 13)
    )
    source = make_source_config(
        id=SMILE_SOURCE_ID,
        seed_urls=[first_page, second_page, private_page],
        allowed_hosts=["smile.ustc.edu.cn"],
    )
    store = make_store(source)
    first, second, alias, titled, login, non_document = map(_smile_form, range(1, 7))
    other_origin = _smile_form(7) + "?utm_source=download"
    private_form = _smile_form(8)
    form_title = "关于开展2021年5·25心理健康教育主题活动月的通知"

    def link(url, caption):
        return f'<a href="{escape(url.replace("https:", "http:", 1))}">{caption}</a>'

    def article(title, body):
        return _html(title, urls=[]).replace("</article>", f"<p>{title}</p>{body}</article>")

    pages = {
        first_page: article(
            "关于申报心理健康工作站试点建设合格单位的通知",
            f"<p>附件1：《工作站申报表》（{link(first, '点击下载')}{link(second, '附件')}）</p>"
            f"<p>附件2: 学字〔2018〕5号《工作站管理办法（试行）》（{link(alias, '点击下载附件')}）</p>"
            f"<p>{link(other_origin, '旁路')}</p>",
        ),
        second_page: article(
            form_title,
            f"<p>附件：《主题活动总结表》（{link(titled, '点击下载本通知及附件')}）</p>"
            f"<p>{link(login, '登录')}{link(non_document, '损坏文件')}</p>",
        ),
        private_page: (
            '<html><title>登录</title><form><input type="password"></form>'
            f'<a href="{private_form}">私人资料</a></html>'
        ),
    }
    same_bytes = _docx("共享附件")
    downloads = {
        first: _docx("报名表"),
        second: same_bytes,
        alias: same_bytes,
        titled: _docx("活动月"),
    }
    store.save_asset(
        url=non_document.replace("https:", "http:", 1),
        source_url=second_page,
        body=_docx("旧 HTTP 缓存不能作为证据"),
        mime_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    )
    requested = []

    def transport(request):
        url = str(request.url)
        requested.append(url)
        if url in pages:
            return httpx.Response(200, headers={"Content-Type": "text/html"}, text=pages[url])
        if url.endswith("sitemap.xml"):
            return httpx.Response(
                200, headers={"Content-Type": "application/xml"}, text="<urlset/>"
            )
        assert "cookie" not in request.headers and "authorization" not in request.headers
        if url == login:
            return httpx.Response(
                302, headers={"Location": "https://xgyth.ustc.edu.cn/usp/home/login"}
            )
        if url == non_document:
            return httpx.Response(
                200,
                headers={"Content-Type": "application/octet-stream"},
                json={"message": "denied"},
            )
        return httpx.Response(
            200, headers={"Content-Type": "application/octet-stream"}, content=downloads[url]
        )

    fetcher = Fetcher(delay=0, transport=httpx.MockTransport(transport))
    fetcher.client.cookies.set("session", "test-session", domain="xgyth.ustc.edu.cn")
    fetcher.client.headers["Authorization"] = "Bearer test-fixture"
    with (
        patch("ustc_crawler.crawl.load_config", return_value=([source], "")),
        patch("ustc_crawler.crawl.Fetcher", return_value=fetcher),
    ):
        result = run_crawl(
            CrawlOptions(db_path=str(store.db_path), data_dir=str(store.data_dir), concurrency=1)
        )

    assert result["errors"] == 2
    assert {url for url in requested if "xgyth.ustc.edu.cn" in url} == {
        *downloads,
        login,
        non_document,
    }
    assert private_page in requested
    assert set(store.asset_paths_for_article(first_page)) == {first, second, alias}
    assert set(store.asset_paths_for_article(second_page)) == {titled}
    batch = _batch(store, "smile-forms")
    items = {item.canonical_url: item for item in batch.items}
    first_item, second_item = items[first_page], items[second_page]
    assert first_item.raw_metadata["attachmentAliases"] == {
        alias: hashlib.sha256(same_bytes).hexdigest(),
    }
    (named,) = [obj for obj in second_item.objects if obj.kind == "asset"]
    assert named.source_url == titled
    assert named.filename == "主题活动总结表.docx"
    assert {obj.filename for obj in first_item.objects if obj.kind == "asset"} == {
        "工作站申报表.docx",
        "工作站管理办法（试行）.docx",
    }
    assert (
        named.content_type
        == "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    )

    store.reindex_extractions(page_urls={first_page, second_page})
    assert set(store.asset_paths_for_article(first_page)) == {first, second, alias}
    assert set(store.asset_paths_for_article(second_page)) == {titled}
    assert store.linked_public_document(first, source.id)
    # Prior extraction could record a normalized URL without a literal eligible anchor.
    current = next(a for a in store.sync_article_page() if a.url == first_page)
    paths = store.asset_paths_for_article(first_page)
    old_link = normalize_url(other_origin)
    store.save_article_and_enqueue_for_sync(current, document_urls={old_link})
    assert not store.linked_public_document(old_link, source.id)
    current.body_html = ""
    assert all(
        obj.kind != "asset"
        for obj in spool_article_objects(current, store.data_dir, asset_paths=paths)
    )


def _zip_file():
    data = BytesIO()
    with ZipFile(data, "w") as package:
        package.writestr("申请表.txt", "申请表")
    return data.getvalue()


def _rar4(files=1, flags=0, main_flags=0):
    def block(kind, flags, data):
        head = struct.pack("<BHH", kind, flags, 7 + len(data)) + data
        return struct.pack("<H", crc32(head) & 0xFFFF) + head

    main = block(0x73, main_flags, bytes(6))
    file = struct.pack("<IIBIIBBHI", 1, 1, 2, crc32(b"x"), 0, 20, 0x30, 1, 0)
    entry = block(0x74, 0x8000 | flags, file + b"f") + b"x"
    return b"Rar!\x1a\x07\x00" + main + entry * files + block(0x7B, 0x4000, b"")


def _rar5(files=1, flags=2, main_flags=0):
    # All integers in these short stored-file headers fit in a one-byte vint.
    def block(data):
        head = bytes([len(data)]) + data
        return struct.pack("<I", crc32(head)) + head

    main = block(bytes([1, 0, main_flags]))
    entry = block(bytes([2, flags, 1, 4, 1, 0]) + struct.pack("<I", crc32(b"x")) + b"\0\0\1f")
    end = block(bytes([5, 0, 0]))
    return b"Rar!\x1a\x07\x01\x00" + main + (entry + b"x") * files + end


@pytest.mark.parametrize(
    ("ext", "archive_bytes", "mime"),
    [
        ("zip", _zip_file(), "application/zip"),
        ("rar", _rar4(), "application/vnd.rar"),
        ("rar", _rar5(), "application/vnd.rar"),
    ],
)
@pytest.mark.parametrize("incremental", [False, True])
def test_only_article_archives_survive_a_restart(
    make_store, make_source_config, incremental, ext, archive_bytes, mime
):
    source = make_source_config(seed_urls=[])
    store = make_store(source)
    store.enqueue(URL, source.id, 1, ROOT)
    download = ROOT + f"files/42.{ext.upper()}%20?version=1"
    html = _html(urls=[download]).replace(
        ">附件</a>", f""" sudyfile-attr="{{'title':'报名表汇总.{ext}'}}">附件</a>"""
    )
    html = html.replace("</body>", f'<nav><a href="/site.{ext}">网站下载</a></nav></body>')
    options = CrawlOptions(
        db_path=str(store.db_path),
        data_dir=str(store.data_dir),
        incremental=incremental,
        concurrency=1,
        max_pages=1,
    )
    response = FetchResponse(URL, URL, 200, "text/html", {}, html.encode())
    with (
        patch("ustc_crawler.crawl.load_config", return_value=([source], "")),
        patch("ustc_crawler.crawl.Fetcher.fetch", return_value=response) as fetch,
    ):
        assert run_crawl(options)["errors"] == 0
        assert fetch.await_count == 1 and fetch.await_args.args[0] == URL
    assert [(r["url"], r["linked_document"]) for r in store.pending()] == [(download, True)]
    original = _batch(store, "original").items[0]
    IngestionOutbox(store.database).mark_batch("original", status="acked")
    store.enqueue(ROOT + "unrelated." + ext, source.id, 1, ROOT)
    received = FetchResponse(
        download, ROOT + "opaque", 200, "application/octet-stream", {}, archive_bytes
    )
    options.max_pages = 10
    with (
        patch("ustc_crawler.crawl.load_config", return_value=([source], "")),
        patch("ustc_crawler.crawl.Fetcher.fetch", return_value=received) as fetch,
        patch.object(ZipFile, "open", side_effect=AssertionError("must not unpack files")),
    ):
        assert run_crawl(options)["attachment_updates"] == 1
        assert run_crawl(options)["attachment_updates"] == 0
        fetch.assert_awaited_once_with(download, max_bytes=MAX_OBJECT_SIZE)
    updated = _batch(store, "with-archive").items[0]
    assert updated.objects[:2] == original.objects and len(updated.objects) == 3
    archive = updated.objects[-1]
    assert archive.source_url == download and archive.content_type == mime
    assert archive.sha256 == hashlib.sha256(archive_bytes).hexdigest()
    assert archive.filename == f"报名表汇总.{ext}"


@pytest.mark.parametrize("archive", [_rar4, _rar5])
def test_rar_must_have_complete_bounded_headers_and_a_file(archive):
    url = ROOT + "uploads/cases.rar"
    body = archive()
    assert not document_download_error(url, body)
    for limit in range(len(body)):
        assert document_download_error(url, body[:limit])
    for index in (10, 22, -2):
        damaged = bytearray(body)
        damaged[index] ^= 0x20
        assert document_download_error(url, bytes(damaged))
    assert not document_download_error(url, archive(8192))
    for invalid in (
        archive(0),
        archive(8193),
        archive(main_flags=1),
        _rar4(main_flags=0x80),
        body + b"more",
        _zip_file(),
    ):
        assert document_download_error(url, invalid)


@pytest.mark.parametrize(
    ("extension", "body"),
    [("zip", _zip_file()), ("rar", _rar4()), ("rar", _rar5())],
)
def test_file_archive_validation_uses_disk_backed_reading(tmp_path, extension, body):
    path = tmp_path / f"archive.{extension}"
    path.write_bytes(body)
    assert not document_download_file_error(ROOT + path.name, path, body[:65_536])
    path.write_bytes(body[:-1])
    assert document_download_file_error(ROOT + path.name, path, body[:65_536])


@pytest.mark.parametrize(
    "declared",
    ["application/octet-stream", "application/vnd.ms-powerpoint", "text/plain"],
)
def test_large_disk_spilled_pptx_uses_bounded_package_labels(tmp_path, declared):
    data = BytesIO()
    with ZipFile(data, "w") as package:
        package.writestr("[Content_Types].xml", "<Types/>")
        package.writestr("ppt/presentation.xml", "<Presentation/>")
    body = data.getvalue()
    path = tmp_path / "slide.pptx"
    path.write_bytes(body)

    assert download_media_type_file(ROOT + path.name, declared, path, body[:65_536]) == (
        "application/vnd.openxmlformats-officedocument.presentationml.presentation"
    )


def test_zip64_locator_is_rejected_before_directory_parsing(tmp_path):
    path = tmp_path / "untrusted.pptx"
    eocd = b"PK\x05\x06" + struct.pack("<HHHHIIH", 0, 0, 1, 1, 0, 0, 0)
    body = b"PK\x03\x04" + bytes(26) + b"PK\x06\x07" + bytes(16) + eocd
    path.write_bytes(body)

    with patch("ustc_crawler.canonicalize.ZipFile", side_effect=AssertionError("parsed ZIP64")):
        assert (
            download_media_type_file(
                ROOT + path.name, "application/octet-stream", path, body[:65_536]
            )
            == "application/octet-stream"
        )


@pytest.mark.parametrize(
    ("requested", "accepted"),
    [("download?fileid=5", True), ("files/guide.zip", False)],
)
def test_same_site_archive_redirect_keeps_the_original_article_link(
    make_store, make_source_config, requested, accepted
):
    source = make_source_config(seed_urls=[])
    store = make_store(source)
    url = ROOT + requested
    article = extract_page(URL, _html(urls=[url]), "text/html", source.id).article
    store.save_article_and_enqueue_for_sync(article, document_urls={url})
    store.enqueue(url, source.id, 2, URL)
    response = FetchResponse(
        url, ROOT + "files/name.rar", 200, "application/octet-stream", {}, _rar5()
    )
    with patch("ustc_crawler.crawl.Fetcher.fetch", return_value=response):
        result = _resume(store, source)
    if accepted:
        assert result["attachment_updates"] == 1
        [obj] = [f for f in _batch(store, "named").items[0].objects if f.kind == "asset"]
        assert obj.source_url == url and obj.content_type == "application/vnd.rar"
        assert obj.sha256 == hashlib.sha256(response.body).hexdigest()
    else:
        assert result["errors"] == 1 and not store.asset_paths_for_article(URL)


@pytest.mark.parametrize(
    ("ext", "body"),
    [
        ("zip", b"<html>login</html>"),
        ("zip", b"PK\x03\x04invalid"),
        ("zip", _zip_file()[:-8]),
        ("rar", b"Rar!\x1a\x07\x01\x00" + bytes(4) + b"\x80" * 12),
        ("rar", _rar4(flags=1)),
        ("rar", _rar5(flags=2 | 0x10)),
    ],
)
def test_invalid_archive_is_not_a_public_download(make_store, make_source_config, ext, body):
    source = make_source_config(seed_urls=[])
    store = make_store(source)
    url = ROOT + "files/data." + ext
    article = extract_page(URL, _html(urls=[url]), "text/html", source.id).article
    store.save_article_and_enqueue_for_sync(article, document_urls={url})
    store.enqueue(url, source.id, 2, URL)
    response = FetchResponse(url, url, 200, "application/zip", {}, body)
    with patch("ustc_crawler.crawl.Fetcher.fetch", return_value=response):
        result = _resume(store, source)
    assert result["errors"] == 1 and result["attachment_updates"] == 0
    assert (
        store.save_asset(
            url=url,
            source_url=URL,
            body=body,
            mime_type="application/zip",
            refresh_publications=True,
        )
        is None
    )
    assert not store.pending_article_assets()
    assert not store.asset_paths_for_article(URL)


@pytest.mark.parametrize(
    ("name", "body"),
    [
        ("clip.mp4", b"\x00\x00\x00\x20ftypisom\x00\x00\x02\x00isomiso2avc1mp41"),
        ("lecture.webm", b"\x1aE\xdf\xa3webm"),
        ("audio.mp3", b"ID3\x04\x00\x00\x00\x00\x00\x00"),
    ],
)
def test_direct_media_requires_a_matching_file_signature(name, body):
    assert not document_download_error(ROOT + name, body)
    assert document_download_error(ROOT + name, b"<html><title>player</title></html>")


@pytest.mark.parametrize(("ext", "body"), [("zip", _zip_file()), ("rar", _rar5())])
def test_archive_redirect_must_stay_with_its_public_source(
    make_store, make_source_config, ext, body
):
    source = make_source_config(seed_urls=[])
    store = make_store(source)
    url = ROOT + "files/guide." + ext
    article = extract_page(URL, _html(urls=[url]), "text/html", source.id).article
    store.save_article_and_enqueue_for_sync(article, document_urls={url})
    store.enqueue(url, source.id, 2, URL)
    redirect = "https://another.example.test/files/guide." + ext
    response = FetchResponse(url, redirect, 200, "application/octet-stream", {}, body)
    with patch("ustc_crawler.crawl.Fetcher.fetch", return_value=response):
        result = _resume(store, source)
    assert result["errors"] == 1 and result["attachment_updates"] == 0
    assert not store.asset_paths_for_article(URL)


def test_nested_editor_downloads_remain_separate_after_refresh(make_store, make_source_config):
    source = make_source_config(seed_urls=[])
    store = make_store(source)
    html = _html(urls=[]).replace(
        "</article>",
        '<a href="/guide.pdf">报名指南.pdf<a href="/schedule.pdf">日程表.pdf</a></a></article>',
    )
    page = extract_page(URL, html, "text/html", source.id)
    links = article_document_urls(page.article, set(page.links))
    assert links == set(DOCUMENTS)
    inline = MarkdownIt().parse(page.article.body_markdown)
    assert [
        item.attrGet("href")
        for block in inline
        for item in block.children or []
        if item.type == "link_open"
    ] == list(DOCUMENTS)
    assert "报名指南.pdf" in page.article.body_markdown
    assert "日程表.pdf" in page.article.body_markdown

    store.save_article_and_enqueue_for_sync(page.article, document_urls=links)
    first = _batch(store, "body").items[0]
    IngestionOutbox(store.database).mark_batch("body", status="acked")
    for url in DOCUMENTS:
        _save(store, url)
    assert _resume(store, source)["attachment_updates"] == 1
    (updated,) = _batch(store, "downloads").items
    assert updated.objects[:2] == first.objects
    assert {o.source_url: o.sha256 for o in updated.objects if o.kind == "asset"} == {
        url: hashlib.sha256(data).hexdigest() for url, data in DOCUMENTS.items()
    }
    assert _resume(store, source)["attachment_updates"] == 0


def test_vsb_named_download_can_be_a_file_or_a_verification_page(make_store, make_source_config):
    store = make_store()
    source = make_source_config()
    route = ROOT + "system/_content/download.jsp?owner=7&urltype=news.DownloadAttachUrl&wbfileid="
    html = """<title>关于实验室开放日安排的通知</title>
        <form name="_newscontent_fromname">
        <div class="v_news_content"><p>同学们请先查阅开放日的详细日程，再提交报名材料。</p></div>
        <p><ul>
        <li><a href="/system/_content/download.jsp?urltype=news.DownloadAttachUrl&owner=7&wbfileid=1">日程表.pdf</a></li>
        <li><a href="/system/_content/download.jsp?urltype=news.DownloadAttachUrl&owner=7&wbfileid=2">报名表.docx</a></li>
        </ul></p></form>"""
    page = extract_page(URL, html, source_id=source.id)
    assert article_document_urls(page.article, set(page.links)) == {route + "1", route + "2"}
    assert "报名表.docx" in page.article.body_markdown

    async def fetch(url, **kwargs):
        mime = "text/html"
        if url.endswith("sitemap.xml"):
            mime, body = "application/xml", b"<urlset/>"
        elif url == URL:
            body = html.encode()
        elif url == route + "1":
            mime, body = "application/pdf", b"%PDF-calendar"
        elif url == route + "2":
            body = "<title>附件下载</title><p>请输入验证码</p>".encode()
        else:
            body = f'<a href="{URL}">实验室开放日安排</a>'.encode()
        return FetchResponse(url, url, 200, mime, {"content-type": mime}, body)

    with patch("ustc_crawler.crawl.Fetcher.fetch", side_effect=fetch):
        result = _resume(store, source)
    assert result["errors"] == 0
    assert store.page_snapshot(route + "2") is not None
    assert set(store.asset_paths_for_article(URL)) == {route + "1"}
    (published,) = _batch(store, "vsb-downloads").items
    assert published.canonical_url == URL
    (asset,) = [o for o in published.objects if o.kind == "asset"]
    assert asset.source_url == route + "1"
    assert asset.sha256 == hashlib.sha256(b"%PDF-calendar").hexdigest()


@pytest.mark.parametrize(
    "wrapper",
    ["<div hidden>{}</div>", '<a href="/article">{}</a>', "<aside>{}</aside>", "<pre>{}</pre>"],
)
def test_inactive_embeds_cannot_create_a_publication_or_schedule_a_download(wrapper):
    embed = wrapper.format('<embed src="/__local/visit.mp4?e=.mp4">')
    html = f"""<html><head><title>校友返校活动</title></head><body>
        <div class="v_news_content">{embed}</div></body></html>"""
    page = extract_page(URL, html, "text/html", "news")
    assert ROOT + "__local/visit.mp4?e=.mp4" not in page.links
    assert page.article is None


@pytest.mark.parametrize(
    "player",
    [
        '<script name="_videourl" vurl="/__local/visit.mp4?e=.mp4">showVsbVideo()</script>',
        '<embed class="edui-faked-video" type="application/x-shockwave-flash" '
        'src="/__local/visit.mp4?e=.mp4">',
    ],
)
def test_vsb_video_link_survives_an_attachment_refresh(make_store, make_source_config, player):
    source = make_source_config(seed_urls=[])
    store = make_store(source)
    video = ROOT + "__local/visit.mp4?e=.mp4"
    html = f"""<html><head><title>校友返校活动</title></head><body>
        <div class="v_news_content"><p>{player}</p></div></body></html>"""
    page = extract_page(URL, html, "text/html", source.id)
    links = article_document_urls(page.article, set(page.links))
    assert links == {video}
    assert page.article.body_markdown == f"[视频]({video})"
    store.save_article_and_enqueue_for_sync(page.article, document_urls=links)
    first = _batch(store, "body").items[0]
    assert [obj.kind for obj in first.objects] == ["body_html", "body_markdown"]
    IngestionOutbox(store.database).mark_batch("body", status="acked")

    movie = b"\x00\x00\x00\x20ftypisom\x00\x00\x02\x00isomiso2avc1mp41"
    store.save_asset(
        url=video, source_url=URL, body=movie, mime_type="video/mp4", refresh_publications=True
    )
    assert _resume(store, source)["attachment_updates"] == 1
    updated = _batch(store, "updated").items[0]
    assert updated.objects[:2] == first.objects
    (asset,) = updated.objects[2:]
    assert asset.source_url == video and asset.sha256 == hashlib.sha256(movie).hexdigest()
    assert _resume(store, source)["attachment_updates"] == 0


@pytest.mark.parametrize("over_limit", [False, True])
def test_direct_video_keeps_original_link_and_respects_archive_boundary(
    make_store, make_source_config, over_limit
):
    source = make_source_config(seed_urls=[])
    store = make_store(source)
    video = ROOT + "_upload/article/videos/lecture.mp4"
    html = f"""<article><h1>公开讲座录像</h1>
        <p>本页面提供公开讲座的完整录像，欢迎校内外读者观看并了解讲座内容。</p>
        <video controls src="{video}"></video></article>"""
    page = extract_page(URL, html, "text/html", source.id)
    article = page.article
    links = article_document_urls(article, set(page.links))
    assert article and links == {video}
    store.save_article_and_enqueue_for_sync(article, document_urls=links)
    assert video in article.body_markdown
    store.enqueue(video, source.id, 2, URL)

    incoming = store.data_dir / ".downloads" / "large-video.tmp"
    incoming.parent.mkdir(parents=True, exist_ok=True)
    size = MAX_ARCHIVED_VIDEO_BYTES + int(over_limit)
    with incoming.open("wb") as handle:
        handle.write(b"\x00\x00\x00\x20ftypisom\x00\x00\x02\x00isomiso2avc1mp41")
        handle.truncate(size)
    db_path, data_dir = store.db_path, store.data_dir
    store.close()
    crawler = AsyncCrawler(CrawlOptions(db_path=str(db_path), data_dir=str(data_dir)))
    crawler.sources = {source.id: source}
    crawler.configured_sources = {source.id: source}

    async def streamed_video(requested, *, max_bytes=None):
        assert requested == video and max_bytes == MAX_OBJECT_SIZE
        return FetchResponse(
            requested_url=video,
            final_url=video,
            status=200,
            content_type="video/mp4",
            headers={},
            body=b"",
            body_path=str(incoming),
        )

    crawler.fetcher.fetch = streamed_video
    try:
        asyncio.run(crawler._process(video, source.id, 2, URL))
    finally:
        asyncio.run(crawler.close())
    assert not incoming.exists()
    with closing(Store(db_path, data_dir)) as store:
        paths = store.asset_paths_for_article(article.url)
        assert bool(store.pending_article_assets()) is not over_limit
        publication, local = spool_publication(article, store.data_dir, asset_paths=paths)
        markdown = next(obj for obj in local if obj.kind == "body_markdown")
        assert video in Path(markdown.local_path).read_text()
        assets = [obj for obj in publication.objects if obj.kind == "asset"]
        if over_limit:
            assert not paths and not assets
        else:
            assert Path(paths[video][0]).stat().st_size == size
            [asset] = assets
            assert asset.source_url == video and asset.size == size


@pytest.mark.parametrize(
    ("url", "body", "label"),
    [
        (
            "https://xcb.ustc.edu.cn/info/1041/20807.htm",
            """<div class="v_news_content"><p><script>var vsb_pdf_image_data = [];
            showVsbpdfIframe("/issue.pdf","100%","600","0","border:1px solid #DDDDDD",
                vsb_pdf_image_data);</script></p></div>""",
            "附件",
        ),
        (
            "https://iat.ustc.edu.cn/x195/7868.jhtml",
            """<div class="News-detail-con"><p class="News-detail-title">季度简报</p>
            <div class="news-detail-news-con" id="newsContent"></div>
            <div class="appendices"><div class="appendices-fl">
                <a href="/issue.pdf"><span class="appendices-span">&gt;第一季度简报.pdf</span></a>
            </div></div></div>""",
            "第一季度简报.pdf",
        ),
    ],
)
def test_pdf_only_article_survives_an_attachment_refresh(
    make_store, make_source_config, url, body, label
):
    host = url.split("/")[2]
    source = make_source_config(seed_urls=[], allowed_hosts=[host])
    store = make_store(source)
    pdf = f"https://{host}/issue.pdf"
    html = f"""<html><head><title>季度简报</title></head><body>{body}
        <footer><a href="/other.pdf">其他资料</a></footer></body></html>"""
    page = extract_page(url, html, "text/html", source.id)
    assert page.article and not page.article.images
    assert page.article.body_markdown == f"[{label}]({pdf})"
    links = article_document_urls(page.article, set(page.links), page_html=html)
    assert links == {pdf}
    store.save_article_and_enqueue_for_sync(page.article, document_urls=links)
    first = _batch(store, "initial").items[0]
    assert [obj.kind for obj in first.objects] == ["body_html", "body_markdown"]
    IngestionOutbox(store.database).mark_batch("initial", status="acked")
    data = b"%PDF-1.4\nquarterly report"
    store.save_asset(
        url=pdf, source_url=url, body=data, mime_type="application/pdf", refresh_publications=True
    )
    assert _resume(store, source)["attachment_updates"] == 1
    updated = _batch(store, "updated").items[0]
    assert updated.objects[:2] == first.objects
    (asset,) = updated.objects[2:]
    assert asset.source_url == pdf and asset.sha256 == hashlib.sha256(data).hexdigest()
    assert _resume(store, source)["attachment_updates"] == 0


def test_late_document_keeps_registered_preview_after_restart(make_store, make_source_config):
    source = make_source_config(seed_urls=[])
    store = make_store(source)
    article = extract_page(URL, _html(), "text/html", source.id).article
    preview = ROOT + "player/page-1.jpg"
    article.images = [
        ImageRef(preview, alt="第一页", title="通知", caption="原始说明"),
        ImageRef(preview, caption="重复引用"),
    ]
    store.save_article_and_enqueue_for_sync(article, document_urls=set(DOCUMENTS))
    first = _batch(store, "body").items[0]
    assert list(first.image_sources.values()) == [preview]
    IngestionOutbox(store.database).mark_batch("body", status="acked")
    bundle = article_bundle_path(store.data_dir, URL)
    bundle.unlink()
    _save(store, next(iter(DOCUMENTS)))

    assert _resume(store, source)["attachment_updates"] == 1
    updated = _batch(store, "updated").items[0]
    assert updated.objects[:2] == first.objects and len(updated.objects) == 3
    assert updated.image_sources == first.image_sources
    assert updated.image_metadata == first.image_metadata
    assert _resume(store, source)["attachment_updates"] == 0
    store.rebuild_article_bundles()
    assert json.loads(bundle.read_text())["images"][0]["caption"] == "原始说明"

    # A new extraction with no images must win even over a stale bundle.
    previous = bundle.read_bytes()
    article.images = []
    store.save_article_and_enqueue_for_sync(article, document_urls=set(DOCUMENTS))
    bundle.write_bytes(previous)
    assert store.sync_article_snapshot_page()[0].article.images == []


@pytest.mark.parametrize(
    ("opening", "closing", "previous"),
    [
        (
            '<table><tr><td><form name="_newscontent_fromname">',
            "</form></td></tr></table>",
            "|  |\n| --- |\n|  |",
        ),
        ("<form>", "</form><p><br></p>", ""),
    ],
    ids=["vsb-layout", "webplus-paragraphs"],
)
def test_static_news_form_rebuild_restores_the_download_and_inline_image(
    make_store, opening, closing, previous
):
    store = make_store()
    html = (
        _html(urls=[])
        .replace("</h1>", f'</h1><div class="wp_articlecontent">{opening}')
        .replace(
            "</article>",
            '<p><a href="/guide.pdf">参观指南.pdf</a></p><p><img src="/map.jpg" alt="路线图"></p>'
            f"{closing}</div></article>",
        )
    )
    page = extract_page(URL, html, "text/html", "news")
    article = page.article
    assert article
    guide = ROOT + "guide.pdf"
    links = article_document_urls(article, set(page.links), page_html=html)
    assert links == {guide}
    expected = article.body_markdown
    assert f"[参观指南.pdf]({guide})" in expected
    assert "/api/publications/images/" in expected
    assert "实验中心" in expected and "| --- |" not in expected

    # Reproduce an old extraction, then rebuild using only the stored HTML.
    _save(store, guide)
    article.body_markdown = previous
    article.images = []
    store.save_article_and_enqueue_for_sync(article, document_urls=links)
    assert store.rebuild_markdown()["changed"] == 1
    snapshot = store.sync_article_snapshot_page()[0]
    assert snapshot.article.body_markdown == expected
    assert snapshot.article.body_html == article.body_html
    item = _batch(store, "static-news").items[0]
    assert list(item.image_sources.values()) == [ROOT + "map.jpg"]
    assert {o.source_url for o in item.objects if o.kind == "asset"} == links
    assert store.rebuild_markdown()["enqueued"] == 0


def test_explicit_markdown_rebuild_refreshes_saved_image_sources(make_store):
    store = make_store()
    article = extract_page(URL, _html(), "text/html", "news").article
    article.images = [ImageRef(ROOT + "old.jpg")]
    article.body_html += '<img src="/body.jpg">'
    store.save_article_and_enqueue_for_sync(article, document_urls=set(DOCUMENTS))
    assert [img.url for img in store.sync_article_snapshot_page()[0].article.images] == [
        ROOT + "old.jpg"
    ]
    assert store.rebuild_markdown()["errors"] == 0
    snapshot = store.sync_article_snapshot_page()[0]
    assert [img.url for img in snapshot.article.images] == [ROOT + "body.jpg"]
    assert "/api/publications/images/" in snapshot.article.body_markdown
    assert store.rebuild_markdown()["enqueued"] == 0


def test_saved_vsb_placeholders_rebuild_clean_markdown_and_image_metadata(make_store):
    store = make_store()
    html = _html(urls=[]).replace(
        "</article>",
        '<figure><img src="/_upload/article/images/poster.jpg" orisrc="/__local/original.jpg" '
        'vurl="/_vsl/abcdef/01234567/12345" vsbhref="vurl" '
        'alt="undefined" title="undefined"><figcaption>原始图片说明</figcaption></figure>'
        '<figure><img src="/_upload/article/images/news.png" orisrc="/__local/news.png" '
        'vurl="/_vsl/abcdef/01234567/34567?e=.png" vsbhref="vurl" '
        'alt="undefined"><figcaption>新闻原图</figcaption></figure>'
        '<p><img src="/__local/titled.jpg" orisrc="/__local/titled-original.jpg" '
        'vurl="/_vsl/abcdef/01234567/23456" vsbhref="vurl" '
        'alt="undefined" title="undefined"></p>'
        '<p><img src="/_upload/article/images/shared.jpg" orisrc="/__local/shared.jpg" '
        'vurl="/_vsl/abcdef/01234567/45678?e=.jpg" vsbhref="vurl" alt="undefined"></p>'
        '<p><img src="/placeholder.jpg" data-src="/_upload/article/images/shared.jpg" '
        'alt="现场照片" title="活动现场"></p>'
        "</article>",
    )
    article = extract_page(URL, html, "text/html", "news").article
    assert article is not None
    image_url = ROOT + "_upload/article/images/poster.jpg"
    news_url = ROOT + "_upload/article/images/news.png"
    shared_url = ROOT + "_upload/article/images/shared.jpg"
    article.images = [
        ImageRef(
            image_url,
            alt="undefined",
            title="undefined",
            caption="原始图片说明",
            article_url=article.url,
        ),
        ImageRef(
            news_url,
            alt="undefined",
            caption="新闻原图",
            article_url=article.url,
        ),
        ImageRef(
            ROOT + "__local/titled.jpg",
            alt="undefined",
            title="数学讲座",
            caption="讲座现场",
            article_url=article.url,
        ),
        ImageRef(shared_url, alt="undefined", article_url=article.url),
    ]
    article.body_markdown = (
        f"![undefined]({local_image_url(image_url)}) "
        f"![undefined]({local_image_url(news_url)}) "
        f"![undefined]({local_image_url(ROOT + '__local/titled.jpg')})"
    )
    expected_metadata = [
        ("", "", "原始图片说明"),
        ("", "", "新闻原图"),
        ("undefined", "数学讲座", "讲座现场"),
        ("undefined", "", ""),
    ]
    store.save_article_and_enqueue_for_sync(article, document_urls=set())
    saved = store.sync_article_snapshot_page()[0].article
    assert [(image.alt, image.title, image.caption) for image in saved.images] == expected_metadata
    _batch(store, "before-rebuild")
    IngestionOutbox(store.database).mark_batch("before-rebuild", status="acked")

    assert store.rebuild_markdown()["errors"] == 0
    snapshot = store.sync_article_snapshot_page()[0].article
    assert f"![]({local_image_url(image_url)})" in snapshot.body_markdown
    assert f"![]({local_image_url(news_url)})" in snapshot.body_markdown
    assert f'![现场照片]({local_image_url(shared_url)} "活动现场")' in snapshot.body_markdown
    assert "undefined" not in snapshot.body_markdown
    assert snapshot.body_html == article.body_html
    assert [
        (image.alt, image.title, image.caption) for image in snapshot.images
    ] == expected_metadata
    item = _batch(store, "after-rebuild").items[0]
    metadata_by_url = {
        item.image_sources[key]: value.model_dump(by_alias=True)
        for key, value in item.image_metadata.items()
    }
    assert metadata_by_url == {
        image_url: {"altText": None, "title": None, "caption": "原始图片说明"},
        news_url: {"altText": None, "title": None, "caption": "新闻原图"},
        ROOT + "__local/titled.jpg": {
            "altText": "undefined",
            "title": "数学讲座",
            "caption": "讲座现场",
        },
        shared_url: {"altText": "undefined", "title": None, "caption": None},
    }


def test_document_streams_keep_32_mib_inline_and_accept_larger_files(
    make_store, make_source_config
):
    store = make_store()
    accepted, oversized = DOCUMENTS
    chunk = b"%PDF-".ljust(1024 * 1024, b"x")

    async def stream(extra):
        for _ in range(32):
            yield chunk
        if extra:
            yield b"x"

    def handler(request):
        url = str(request.url)
        if url in DOCUMENTS:
            return httpx.Response(
                200, content=stream(url == oversized), headers={"content-type": "application/pdf"}
            )
        if url.endswith("sitemap.xml"):
            return httpx.Response(
                200, text="<urlset/>", headers={"content-type": "application/xml"}
            )
        html = _html() if url == URL else f'<a href="{URL}">实验室参观报名通知</a>'
        return httpx.Response(200, text=html, headers={"content-type": "text/html"})

    fetcher = Fetcher(delay=0, transport=httpx.MockTransport(handler))
    with patch("ustc_crawler.crawl.Fetcher", return_value=fetcher):
        result = _resume(store, make_source_config())
    assert result["errors"] == 0
    batch = _batch(store, "document-limit")
    assert batch and len(batch.items) == 1
    assert [(o.source_url, o.size) for o in batch.items[0].objects if o.kind == "asset"] == [
        (accepted, 32 * 1024 * 1024),
        (oversized, 32 * 1024 * 1024 + 1),
    ]


@pytest.mark.parametrize("split", [False, True])
def test_crawl_delivers_late_documents_without_recrawling_the_article(tmp_path, split):
    config = tmp_path / "sources.yaml"
    config.write_text(
        json.dumps(
            {
                "sources": [
                    {
                        "id": "news",
                        "name": "新闻",
                        "seed_urls": [ROOT],
                        "allowed_hosts": ["news.example.test"],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    options = CrawlOptions(
        db_path=str(tmp_path / "crawler.sqlite"),
        data_dir=str(tmp_path),
        config_path=str(config),
        incremental=True,
        concurrency=1,
        delay=0,
        # Two sitemap seeds, the front page and its article precede the downloads.
        max_pages=4 if split else 12,
    )
    fetched = []

    async def fetch(url, **kwargs):
        fetched.append(url)
        if url in DOCUMENTS:
            body, mime = DOCUMENTS[url], "application/pdf"
        else:
            body = (_html() if url == URL else f'<a href="{URL}">实验室参观报名通知</a>').encode()
            mime = "text/html; charset=utf-8"
        return FetchResponse(
            requested_url=url,
            final_url=url,
            status=200,
            body=body,
            headers={"content-type": mime},
            content_type=mime,
        )

    with patch("ustc_crawler.crawl.Fetcher.fetch", side_effect=fetch):
        assert run_crawl(options)["errors"] == 0
        if split:
            with closing(Store(options.db_path, options.data_dir)) as store:
                first = _batch(store, "first")
                assert first and not any(obj.kind == "asset" for obj in first.items[0].objects)
                IngestionOutbox(store.database).mark_batch("first", status="acked")
            options.max_pages = 12
            assert run_crawl(options)["errors"] == 0
    assert fetched.count(URL) == 1
    assert all(fetched.count(url) == 1 for url in DOCUMENTS)
    with closing(Store(options.db_path, options.data_dir)) as store:
        with store.database.session_factory() as session:
            rows = session.scalars(select(SyncOutbox)).all()
            assert len(rows) == 2  # one body, one refresh for both downloads
        batch = _batch(store, "with-files")
        assert batch and len(batch.items) == 1
        item = batch.items[0]
        assert item.canonical_url == URL
        assert {obj.source_url: obj.sha256 for obj in item.objects if obj.kind == "asset"} == {
            url: hashlib.sha256(body).hexdigest() for url, body in DOCUMENTS.items()
        }
        if split:
            original = first.items[0]
            assert datetime.fromisoformat(item.observed_at) > datetime.fromisoformat(
                original.observed_at
            )
            excluded = {"revision_hash", "observed_at", "objects"}
            assert original.model_dump(exclude=excluded) == item.model_dump(exclude=excluded)
            assert _batch(store, "first") == first
        assert _batch(store, "nothing-left") is None


@pytest.mark.parametrize(
    ("max_pages", "per_source", "backlog"),
    [(4, 0, False), (0, 4, False), (4, 8, True), (8, 4, True)],
)
def test_new_article_documents_share_priority_with_the_starting_queue(
    make_store, make_source_config, max_pages, per_source, backlog
):
    source = make_source_config(seed_urls=[])
    store = make_store(source)
    store.enqueue(URL, source.id, 1, ROOT)
    for i in range(8):
        store.enqueue(ROOT + f"news/{i}/", source.id, 2, ROOT)
    old = ROOT + "previous.pdf"
    if backlog:
        page = extract_page(ROOT + "info/1/12345.htm", _html(urls=[old]), "text/html", source.id)
        store.save_article_and_enqueue_for_sync(page.article, document_urls={old})
        store.enqueue(old, source.id, 2, page.article.url)
    fetched = []

    async def fetch(url, **kwargs):
        fetched.append(url)
        if url.endswith(".pdf"):
            body, mime = DOCUMENTS.get(url, b"%PDF-previous"), "application/pdf"
        else:
            body, mime = (_html() if url == URL else "<html>news</html>").encode(), "text/html"
        return FetchResponse(url, url, 200, mime, {}, body)

    options = CrawlOptions(
        db_path=str(store.db_path),
        data_dir=str(store.data_dir),
        incremental=True,
        max_pages=max_pages,
        max_pages_per_source=per_source,
        concurrency=1,
        delay=0,
    )
    with (
        patch("ustc_crawler.crawl.load_config", return_value=([source], "")),
        patch("ustc_crawler.crawl.Fetcher.fetch", side_effect=fetch),
    ):
        result = run_crawl(options)
        assert result["errors"] == 0 and result["processed"] == len(fetched) == 4
        assert URL in fetched
        assert len([u for u in fetched if u.endswith(".pdf")]) == 1
        assert (old in fetched) == backlog
        assert result["attachment_updates"] == 1
        batch = _batch(store, "first")
        current = next(item for item in batch.items if item.canonical_url == URL)
        assert {o.source_url for o in current.objects if o.kind == "asset"} == (
            set(fetched) & DOCUMENTS.keys()
        )
        assert all(r["priority"] <= 500 for r in store.pending() if r["url"] in DOCUMENTS)
        IngestionOutbox(store.database).mark_batch("first", status="acked")
        assert run_crawl(options)["attachment_updates"] == 1
        assert fetched.count(URL) == 1
        assert len(set(fetched) & DOCUMENTS.keys()) == (1 if backlog else 2)


@pytest.mark.parametrize(("max_pages", "per_source"), [(4, 0), (0, 4), (4, 12), (12, 4)])
def test_incremental_budgets_drain_article_documents_among_recurring_seeds(
    make_store, make_source_config, max_pages, per_source
):
    source = make_source_config(seed_urls=[ROOT + f"news/{i}/" for i in range(12)])
    store = make_store(source)
    article = extract_page(URL, _html(), "text/html", source.id).article
    store.save_article_and_enqueue_for_sync(article, document_urls=set(DOCUMENTS))
    assert _batch(store, "body")
    IngestionOutbox(store.database).mark_batch("body", status="acked")
    unrelated = ROOT + "menu.pdf"
    for url in [unrelated, *DOCUMENTS]:
        store.enqueue(url, source.id, 3, URL)

    fetched = []

    async def fetch(url, **kwargs):
        fetched.append(url)
        return FetchResponse(
            requested_url=url,
            final_url=url,
            status=200,
            body=DOCUMENTS.get(url, b"<html>news</html>"),
            content_type="application/pdf" if url in DOCUMENTS else "text/html",
            headers={},
        )

    options = CrawlOptions(
        db_path=str(store.db_path),
        data_dir=str(store.data_dir),
        incremental=True,
        max_pages=max_pages,
        max_pages_per_source=per_source,
        concurrency=2,
        delay=0,
    )
    with (
        patch("ustc_crawler.crawl.load_config", return_value=([source], "")),
        patch("ustc_crawler.crawl.Fetcher.fetch", side_effect=fetch),
    ):
        for _ in range(2):
            fetched.clear()
            result = run_crawl(options)
            assert result["errors"] == 0
            assert result["processed"] == len(fetched) == 4
            assert len(set(fetched) & DOCUMENTS.keys()) == 1
            assert unrelated not in fetched
            assert result["attachment_updates"] == 1

    batch = _batch(store, "complete")
    assert len(batch.items) == 1 and batch.items[0].canonical_url == URL
    assert {obj.source_url for obj in batch.items[0].objects if obj.kind == "asset"} == set(
        DOCUMENTS
    )
    assert unrelated in {row["url"] for row in store.pending()}


@pytest.mark.parametrize("single_slot", [False, True])
def test_secondary_document_backlogs_rotate_without_rediscovering_articles(
    make_store, make_source_config, tmp_path, single_slot
):
    def source(name):
        host = f"{name}.example.test"
        return make_source_config(id=name, allowed_hosts=[host], seed_urls=[f"https://{host}/"])

    secondary = [source(name) for name in ("mba", "nsrl", "xcb")]
    discovery = [source(f"discovery-{index}") for index in range(6)]
    store = make_store(secondary + discovery)
    units = tmp_path / "units.json"
    units.write_text('{"units":[]}', encoding="utf-8")
    now = datetime.fromisoformat("2026-12-22T00:00:00+08:00")
    if single_slot:
        # Under a one-request limit, leave the due seed as the next discovery
        # request so the test exercises selection independently of sitemap priority.
        with patch(
            "ustc_crawler.store.utc_now", return_value=(now - timedelta(days=2)).isoformat()
        ):
            for config in discovery:
                for suffix in ("sitemap.xml", "wp-sitemap.xml"):
                    sitemap = config.seed_urls[0] + suffix
                    store.enqueue(sitemap, config.id)
                    store.mark_done(sitemap)
    documents = {}
    articles = {}
    for config in secondary:
        seed = config.seed_urls[0]
        article_url = f"{seed}2026/0916/c29383a753622/page.htm"
        files = {f"{seed}_upload/article/files/form-{index}.pdf" for index in range(2)}
        articles[article_url] = files
        article = extract_page(
            article_url, _html(urls=sorted(files)), "text/html", config.id
        ).article
        article.publication_type = "notice"
        store.save_article_and_enqueue_for_sync(article, document_urls=files)
        with patch("ustc_crawler.store.utc_now", return_value=now.isoformat()):
            store.enqueue(seed, config.id)
            store.mark_done(seed)
            for url in files:
                store.enqueue(url, config.id, 5, article_url, 300)
                documents[url] = f"%PDF-{url}".encode()
    assert _batch(store, "secondary-bodies")
    IngestionOutbox(store.database).mark_batch("secondary-bodies", status="acked")

    fetched = []

    async def fetch(url, **kwargs):
        fetched.append(url)
        return FetchResponse(
            requested_url=url,
            final_url=url,
            status=200,
            body=documents.get(url, b"<html>News</html>"),
            content_type="application/pdf" if url in documents else "text/html",
            headers={},
        )

    options = CrawlOptions(
        db_path=str(store.db_path),
        data_dir=str(store.data_dir),
        units_path=str(units),
        incremental=True,
        secondary_sources=1 if single_slot else 2,
        max_pages=1 if single_slot else 8,
        max_pages_per_source=4,
        concurrency=1,
    )
    with (
        patch("ustc_crawler.crawl.load_config") as config,
        patch("ustc_crawler.crawl.Fetcher.fetch", side_effect=fetch),
    ):
        config.side_effect = lambda path, include_supplemental=False: (
            (secondary + discovery if include_supplemental else []),
            "",
        )
        if single_slot:
            plan = [(known, None) for known in discovery] + [(None, s) for s in secondary * 2]
        else:
            plan = list(zip(discovery, secondary * 2, strict=True))
        for run, (known, expected) in enumerate(plan, start=1):
            fetched.clear()
            observed = now + timedelta(minutes=run)
            with (
                patch("ustc_crawler.crawl.time.time", return_value=observed.timestamp()),
                patch("ustc_crawler.store.utc_now", return_value=observed.isoformat()),
            ):
                result = run_crawl(options)
            assert result["secondary_sources"] == [s.id for s in (known, expected) if s]
            assert result["attachment_updates"] == int(expected is not None)
            assert result["processed"] == len(fetched) <= options.max_pages
            if expected:
                assert fetched[0] in documents and fetched[0].startswith(expected.seed_urls[0])
            discoveries = fetched[int(expected is not None) :]
            if known:
                assert 1 <= len(discoveries) <= options.max_pages_per_source
                assert all(url.startswith(known.seed_urls[0]) for url in discoveries)
            else:
                assert not discoveries
        with patch(
            "ustc_crawler.crawl.time.time",
            return_value=(now + timedelta(minutes=len(plan) + 1)).timestamp(),
        ):
            assert run_crawl(options)["processed"] == 0

    archive = _batch(store, "secondary-attached")
    assert {item.canonical_url for item in archive.items} == set(articles)
    for item in archive.items:
        assets = {obj.source_url: obj.sha256 for obj in item.objects if obj.kind == "asset"}
        assert assets == {
            url: hashlib.sha256(documents[url]).hexdigest() for url in articles[item.canonical_url]
        }


def test_one_secondary_slot_rotates_overdue_listing_and_document_recovery(
    make_store, make_source_config, tmp_path
):
    documents = make_source_config(id="documents", seed_urls=[ROOT])
    channel_seed = "https://science.example.test/"
    channel = make_source_config(
        id="channel", allowed_hosts=["science.example.test"], seed_urls=[channel_seed]
    )
    store = make_store([documents, channel])
    units = tmp_path / "units.json"
    units.write_text('{"units":[]}', encoding="utf-8")
    now = datetime.fromisoformat("2026-12-23T00:00:00+08:00")
    queued = now - timedelta(days=3)
    listing = channel_seed + "2635/list.htm"
    store.enqueue(listing, channel.id, 2, channel_seed)
    store.save_page(
        PageDocument(
            listing,
            listing,
            200,
            "text/html",
            queued.isoformat(),
            "",
            listing,
            "",
            [],
            [],
            page_kind="news_listing",
            access_mode="public",
        ),
        channel.id,
        2,
        channel_seed,
    )
    article = extract_page(URL, _html(), "text/html", documents.id).article
    store.save_article_and_enqueue_for_sync(article, document_urls=set(DOCUMENTS))
    assert _batch(store, "body")
    IngestionOutbox(store.database).mark_batch("body", status="acked")
    with patch("ustc_crawler.store.utc_now", return_value=queued.isoformat()):
        for url in DOCUMENTS:
            store.enqueue(url, documents.id, 3, URL)
    with patch("ustc_crawler.store.utc_now", return_value=now.isoformat()):
        for config in (documents, channel):
            store.enqueue(config.seed_urls[0], config.id)
            store.mark_done(config.seed_urls[0])

    options = CrawlOptions(
        db_path=str(store.db_path),
        data_dir=str(store.data_dir),
        units_path=str(units),
        incremental=True,
        secondary_sources=1,
        max_pages=1,
        max_pages_per_source=1,
        concurrency=1,
        news_first=False,
    )
    requests = []

    async def fetch(url, **kwargs):
        requests.append(url)
        if url in DOCUMENTS:
            return FetchResponse(url, url, 200, "application/pdf", {}, DOCUMENTS[url])
        return FetchResponse(url, url, 200, "application/xml", {}, b"<urlset/>")

    with (
        patch("ustc_crawler.crawl.load_config") as load_config,
        patch("ustc_crawler.crawl.Fetcher.fetch", side_effect=fetch),
    ):
        load_config.side_effect = lambda path, include_supplemental=False: (
            [documents, channel] if include_supplemental else [],
            "",
        )
        for minute, expected in enumerate((documents, channel, documents), start=1):
            observed = now + timedelta(minutes=minute)
            with (
                patch("ustc_crawler.crawl.time.time", return_value=observed.timestamp()),
                patch("ustc_crawler.crawl.datetime") as clock,
                patch("ustc_crawler.store.utc_now", return_value=observed.isoformat()),
            ):
                clock.now.return_value = observed
                result = run_crawl(options)
            assert result["secondary_sources"] == [expected.id]
            assert result["processed"] == 1
            assert result["attachment_updates"] == int(expected == documents)
    assert set(requests[::2]) == DOCUMENTS.keys()
    assert requests[1].startswith(channel_seed) and requests[1].endswith("sitemap.xml")


def test_secondary_document_recovery_ignores_ineligible_frontier(
    make_store, make_source_config, tmp_path
):
    seed = "https://mba.ustc.edu.cn/"
    config = make_source_config(id="mba", allowed_hosts=["mba.ustc.edu.cn"], seed_urls=[seed])
    store = make_store(config)
    units = tmp_path / "units.json"
    units.write_text('{"units":[]}', encoding="utf-8")
    now = datetime.fromisoformat("2026-12-22T00:00:00+08:00")
    private = f"{seed}info/1001/23502.htm"
    blocked = "https://outside.example.test/attachment.pdf"
    pdfs = {
        name: f"{seed}{name}.pdf"
        for name in ("too-deep", "stale", "oversized", "legacy", "unlinked", "private", "error")
    }
    article = extract_page(URL.replace(ROOT, seed), _html(urls=[]), "text/html", config.id).article
    article.publication_type = "notice"
    public = {
        blocked,
        pdfs["too-deep"],
        pdfs["stale"],
        pdfs["oversized"],
        pdfs["legacy"],
        pdfs["error"],
    }
    store.save_article_and_enqueue_for_sync(article, document_urls=public)
    private_article = extract_page(private, _html(urls=[]), "text/html", config.id).article
    private_article.publication_type = "notice"
    store.save_article_and_enqueue_for_sync(private_article, document_urls={pdfs["private"]})
    for url, error, access in (
        (private, "", "login_required"),
        (pdfs["oversized"], "body exceeds 33554432 bytes", "public"),
    ):
        store.save_page(
            PageDocument(
                url,
                url,
                413 if error else 200,
                "text/html",
                now.isoformat(),
                "",
                url,
                "",
                [],
                [],
                error=error,
                page_kind="error",
                access_mode=access,
            ),
            config.id,
            3,
        )
    store.save_asset(
        url=pdfs["legacy"].replace("https:", "http:"),
        source_url=article.url,
        body=b"%PDF-legacy",
        mime_type="application/pdf",
    )
    store.save_article_hint(pdfs["stale"], "2025-12-01", article.url)
    with patch("ustc_crawler.store.utc_now", return_value=now.isoformat()):
        store.enqueue(seed, config.id)
        store.mark_done(seed)
        for url in public | {pdfs["unlinked"], pdfs["private"]}:
            store.enqueue(url, config.id, 6 if url == pdfs["too-deep"] else 3, article.url)
        store.mark_done(pdfs["error"], "HTTP 503")
    options = CrawlOptions(
        db_path=str(store.db_path),
        data_dir=str(store.data_dir),
        units_path=str(units),
        incremental=True,
        secondary_sources=2,
        max_pages_per_source=4,
        max_depth=5,
        since="2026-01-01",
    )
    with (
        patch("ustc_crawler.crawl.time.time", return_value=now.timestamp()),
        patch("ustc_crawler.crawl.load_config", return_value=([config], "")) as load_config,
        patch("ustc_crawler.crawl.Fetcher.fetch") as fetch,
    ):
        load_config.side_effect = lambda path, include_supplemental=False: (
            ([config] if include_supplemental else []),
            "",
        )
        assert run_crawl(options)["secondary_sources"] == []
        fetch.assert_not_awaited()


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        ({"max_pages_per_source": 4}, 2),
        ({"max_pages": 4, "max_pages_per_source": 4}, 1),
        ({"max_pages": 2}, 1),
        ({"max_pages": 1}, 0),
        ({"max_pages": 4, "incremental": False}, 0),
        ({"max_pages": 4, "news_first": False}, 0),
        ({"max_pages": 4, "max_depth": 1}, 0),
        ({}, 0),
    ],
)
def test_document_priority_is_bounded_across_sources_and_never_persisted(
    make_store, make_source_config, options, expected
):
    sources = [
        make_source_config(id=host, seed_urls=[], allowed_hosts=[host])
        for host in ("news.one.test", "news.two.test")
    ]
    store = make_store(sources)
    for source in sources:
        root = f"https://{source.id}/"
        docs = {root + name for name in ("a.pdf", "b.pdf")}
        page = extract_page(root + "info/1/12345.htm", _html(urls=docs), "text/html", source.id)
        store.save_article_and_enqueue_for_sync(page.article, document_urls=docs)
        store.enqueue(root, source.id, 0, "", 900)
        for url in docs:
            store.enqueue(url, source.id, 2, page.article.url, 300)

    async def queued():
        crawler = AsyncCrawler(
            CrawlOptions(
                db_path=str(store.db_path),
                data_dir=str(store.data_dir),
                **{"incremental": True, **options},
            )
        )
        try:
            crawler.sources = {s.id: s for s in sources}
            await crawler._seed_queue()
            return [crawler.queue.get_nowait()[2] for _ in range(crawler.queue.qsize())]
        finally:
            await crawler.close()

    urls = asyncio.run(queued())
    assert all(url.endswith(".pdf") for url in urls[:expected])
    assert urls[expected].endswith("/")
    if expected == 2:
        assert {url.split("/")[2] for url in urls[:expected]} == {s.id for s in sources}
    assert all(row["priority"] <= 500 for row in store.pending() if row["url"].endswith(".pdf"))


def test_revisions_within_one_second_keep_the_latest_even_when_hash_sorts_backwards(make_store):
    store = make_store()
    article = extract_page(URL, _html(), "text/html", "news").article
    with patch("ustc_crawler.sync.outbox.datetime") as clock:
        clock.now.side_effect = [datetime(2026, 12, 20, 10, 0, 0, us) for us in (1000, 1080)]
        article.title = "补充通知"
        first = store.enqueue_article_for_sync(article)
        article.title = "关于开放实验室参观报名的通知"
        second = store.enqueue_article_for_sync(article)
    assert first > second
    assert _batch(store, "tie").items[0].title == article.title


def _resume(store, config):
    # A new writer, no pending frontier rows and no second fetch of the parent.
    with patch("ustc_crawler.crawl.load_config", return_value=([config], "")):
        return run_crawl(
            CrawlOptions(
                db_path=str(store.db_path), data_dir=str(store.data_dir), include_supplemental=True
            )
        )


def _save(store, url, *, parent=URL, **kwargs):
    return store.save_asset(
        url=url,
        source_url=parent,
        body=DOCUMENTS[url],
        mime_type="application/pdf",
        refresh_publications=True,
        **kwargs,
    )


async def _refresh_old_article(options, sources, html, *, depth=2):
    alias = ROOT + "latest.htm"
    crawler = AsyncCrawler(options)
    crawler.sources = {source.id: source for source in sources}
    crawler.source_since = {"news": datetime.fromisoformat("2026-12-01T00:00:00+08:00")}
    response = FetchResponse(alias, URL, 200, "text/html", {}, html.encode())
    try:
        with patch.object(crawler.fetcher, "fetch", return_value=response):
            await crawler._process(alias, "news", depth, ROOT)
    finally:
        await crawler.close()


@pytest.mark.parametrize("mode", ["discovery", "resume", "explicit-since"])
def test_dated_attachment_at_depth_five_respects_article_cutoffs(
    make_store, make_source_config, mode
):
    source = make_source_config(seed_urls=[])
    store = make_store(source)
    document, unrelated = DOCUMENTS
    html = (
        _html(urls=[])
        .replace("</h1>", "</h1><time>2025-09-26</time>")
        .replace(
            "</article>",
            f'<p>2024-11-01 <a href="{document}">学位授予实施细则.pdf</a></p></article>',
        )
    )
    page = extract_page(URL, html, "text/html", source.id)
    assert page.link_dates[document] == "2024-11-01"
    options = CrawlOptions(
        db_path=str(store.db_path), data_dir=str(store.data_dir), incremental=True
    )
    if mode != "discovery":
        # Start after a previous visit saved the article but exhausted its download budget.
        store.save_article_and_enqueue_for_sync(page.article, document_urls={document})
        store.save_article_hint(document, page.link_dates[document], URL)
        store.enqueue(document, source.id, 5, URL)
    else:
        asyncio.run(_refresh_old_article(options, [source], html, depth=4))
    assert [(row["url"], row["depth"]) for row in store.pending()] == [(document, 5)]
    assert store.article_hint(document) == page.link_dates[document]
    store.save_article_hint(unrelated, page.link_dates[document], ROOT)
    store.enqueue(unrelated, source.id, 5, ROOT)
    response = FetchResponse(document, document, 200, "application/pdf", {}, DOCUMENTS[document])
    with (
        patch("ustc_crawler.crawl.load_config", return_value=([source], "")),
        patch("ustc_crawler.crawl.Fetcher.fetch", return_value=response) as fetch,
    ):
        if mode == "explicit-since":
            options.since = "2025-01-01"
            assert run_crawl(options)["attachment_updates"] == 0
            fetch.assert_not_awaited()
            return
        assert run_crawl(options)["attachment_updates"] == 1
        assert run_crawl(options)["attachment_updates"] == 0
        fetch.assert_awaited_once_with(document, max_bytes=MAX_OBJECT_SIZE)
    (item,) = _batch(store, "dated-attachment").items
    (asset,) = (obj for obj in item.objects if obj.kind == "asset")
    assert asset.source_url == document
    assert asset.sha256 == hashlib.sha256(DOCUMENTS[document]).hexdigest()


def test_refresh_of_old_article_queues_only_unseen_documents_and_survives_restart(
    make_store, make_source_config
):
    source = make_source_config(
        seed_urls=[], allowed_hosts=["news.example.test", "lib.ustc.edu.cn"]
    )
    store = make_store(source)
    previous = extract_page(URL, _html(urls=[]), "text/html", source.id).article
    previous.published_at = "2026-07-29"
    store.save_article(previous)
    legacy = "http://lib.ustc.edu.cn/guide.pdf"
    current = legacy.replace("http:", "https:")
    archived, missing = DOCUMENTS
    _save(store, archived)
    store.save_asset(url=legacy, source_url=ROOT, body=b"%PDF-old", mime_type="application/pdf")
    restricted = ROOT + "restricted.pdf"
    store.save_asset(
        url=restricted,
        source_url=ROOT,
        body=b"%PDF-private",
        mime_type="application/pdf",
        access_mode="login_required",
    )
    failed = ROOT + "failed.pdf"
    store.enqueue(failed, source.id, 2, ROOT)
    store.mark_done(failed, "http 403")
    links = [archived, missing, current, restricted, failed, ROOT + "related.htm"]
    html = _html(urls=links).replace("</h1>", "</h1><time>2026-07-29</time>")
    options = CrawlOptions(
        db_path=str(store.db_path), data_dir=str(store.data_dir), incremental=True
    )
    asyncio.run(_refresh_old_article(options, [source], html))
    assert [(row["url"], row["linked_document"]) for row in store.pending()] == [(missing, True)]
    fetched = FetchResponse(missing, missing, 200, "application/pdf", {}, DOCUMENTS[missing])
    with (
        patch("ustc_crawler.crawl.load_config", return_value=([source], "")),
        patch("ustc_crawler.crawl.Fetcher.fetch", return_value=fetched) as fetch,
    ):
        result = run_crawl(options)
        assert result["attachment_updates"] == 1 and result["errors"] == 0
        assert fetch.await_count == 1 and fetch.await_args.args[0] == missing
    batch = _batch(store, "refreshed")
    assert len(batch.items) == 1 and batch.items[0].canonical_url == URL
    assert {obj.source_url for obj in batch.items[0].objects if obj.kind == "asset"} == {
        archived,
        current,
        missing,
    }


@pytest.mark.parametrize(
    "limit", ["since", "depth", "discovery", "target", "low_score", "duplicate"]
)
@pytest.mark.parametrize("extension", ["pdf", "zip"])
def test_refresh_of_old_article_respects_limits(make_store, make_source_config, limit, extension):
    source = make_source_config(discovery_only=limit == "discovery")
    target = make_source_config(
        id="files",
        seed_urls=[],
        allowed_hosts=["files.example.test"],
        discovery_only=limit == "target",
    )
    store = make_store([source, target])
    html = _html(urls=[f"https://files.example.test/report.{extension}"]).replace(
        "</h1>", "</h1><time>2026-07-29</time>"
    )
    article = extract_page(URL, html, "text/html", source.id).article
    assert article.published_at.startswith("2026-07-29")
    store.save_article(article)

    if limit == "duplicate":
        html = html.replace("</article>", "<p>" + "重复正文" * 80 + "</p></article>")
        keeper = extract_page(ROOT + "keeper.htm", html, "text/html", source.id).article
        store.save_article(keeper)
    options = CrawlOptions(
        db_path=str(store.db_path),
        data_dir=str(store.data_dir),
        incremental=True,
        since="2026-08-01" if limit == "since" else "",
        max_depth=2 if limit == "depth" else 0,
        min_value_score=1000 if limit == "low_score" else 16,
    )
    asyncio.run(_refresh_old_article(options, [source, target], html))
    assert not store.pending()


def test_webplus_titles_follow_the_verified_file_across_attachment_refresh(
    make_store, make_source_config
):
    store = make_store()
    base = ROOT + "_upload/article/files/"
    guide, group, alias = (base + name for name in ("a.pdf", "b.pdf", "c.pdf"))
    body = """
        <a href="/_upload/article/files/a.pdf" sudyfile-attr="{'title':'课程指南.pdf'}"></a>
        <a href="/_upload/article/files/b.pdf" sudyfile-attr="{'title':'2503(1).pdf'}">2503(1).pdf</a>
        <a href="/_upload/article/files/c.pdf">下载</a>"""
    html = _html("秋季学期课表", []).replace("</article>", body + "</article>")
    article = extract_page(URL, html, "text/html", "news").article
    links = article_document_urls(article, {guide, group, alias})
    assert links == {guide, group, alias}
    assert "课程指南" not in article.body_markdown
    original = article.body_markdown
    store.save_article_and_enqueue_for_sync(article, document_urls=links)
    for url, data in ((alias, b"%PDF-guide"), (group, b"%PDF-group"), (guide, b"%PDF-guide")):
        path = store.save_asset(
            url=url,
            source_url=URL,
            body=data,
            mime_type="application/pdf",
            refresh_publications=True,
        )
        assert path.stem == hashlib.sha256(data).hexdigest()
    assert _resume(store, make_source_config(seed_urls=[]))["attachment_updates"] == 1
    item = _batch(store, "named").items[0]
    assert {o.source_url: o.filename for o in item.objects if o.kind == "asset"} == {
        guide: "课程指南.pdf",
        group: "秋季学期课表 - 2503(1).pdf",
    }
    assert item.raw_metadata["attachmentAliases"] == {
        alias: hashlib.sha256(b"%PDF-guide").hexdigest()
    }
    IngestionOutbox(store.database).mark_batch("named", status="acked")
    store.save_article_and_enqueue_for_sync(article, document_urls=links)
    assert _batch(store, "again") is None
    assert store.enqueue_article_for_sync(article) == IngestionOutbox.event_id(item)
    assert article.body_markdown == original


def test_course_list_context_names_only_the_exact_archived_documents(tmp_path):
    first = ROOT + "files/course-version.pdf"
    second = ROOT + "files/course-outline.pdf"
    third = ROOT + "files/course-previous-version.pdf"
    manual = ROOT + "files/manual-name.pdf"
    exchange = ROOT + "files/exchange-guide.pdf"
    participants = ROOT + "files/exchange-participants.pdf"
    body = f"""
        <dl>
          <dt><a href="{ROOT}programs/version">2013版</a> 数学学院</dt>
          <dd><ul>
            <li>计算机专业培养方案： <a href="{first}">05版 (39).pdf</a>
                <a href="{third}">06版 (40).pdf</a></li>
            <li>软件工程专业培养方案： <a href="{second}">课程大纲.pdf</a></li>
          </ul></dd>
          <dt>版本归档</dt>
          <dd><a href="{manual}">手工名称.pdf</a></dd>
        </dl>
        <ul>
          <li>复旦大学/上海医科大学：
            <a href="{exchange}">交流申请指南.pdf</a> / <a href="{participants}">交流名单.pdf</a>
          </li>
        </ul>
    """
    article = extract_page(
        URL, _html(urls=[]).replace("</article>", body + "</article>"), "text/html", "news"
    ).article
    original_markdown = article.body_markdown
    payloads = {
        first: b"%PDF-course-version",
        second: b"%PDF-course-outline",
        third: b"%PDF-course-previous-version",
        manual: b"%PDF-manual-name",
        exchange: b"%PDF-exchange-guide",
        participants: b"%PDF-exchange-participants",
    }
    paths = {}
    for url, payload in payloads.items():
        digest = hashlib.sha256(payload).hexdigest()
        path = tmp_path / ("uploaded-manual.pdf" if url == manual else f"{digest}.pdf")
        path.write_bytes(payload)
        paths[url] = (path, "application/pdf")

    files = {
        obj.source_url: obj
        for obj in spool_article_objects(article, tmp_path, asset_paths=paths)
        if obj.kind == "asset"
    }

    assert {url: obj.filename for url, obj in files.items()} == {
        first: "数学学院 - 计算机专业培养方案 - 05版 (39).pdf",
        second: "数学学院 - 软件工程专业培养方案 - 课程大纲.pdf",
        third: "数学学院 - 计算机专业培养方案 - 06版 (40).pdf",
        manual: paths[manual][0].name,
        exchange: "复旦大学 上海医科大学 - 交流申请指南.pdf",
        participants: "复旦大学 上海医科大学 - 交流名单.pdf",
    }
    assert {url: obj.sha256 for url, obj in files.items()} == {
        url: hashlib.sha256(payload).hexdigest() for url, payload in payloads.items()
    }
    assert article.body_markdown == original_markdown


def test_context_file_title_is_not_duplicated_with_link_name(tmp_path):
    url = ROOT + "files/opaque-document.pdf"
    html = _html(urls=[]).replace(
        "</article>",
        f'<dl><dt>05版 (39).pdf</dt><dd><a href="{url}">hit.pdf</a></dd></dl></article>',
    )
    article = extract_page(URL, html, "text/html", "news").article
    payload = b"%PDF-opaque"
    digest = hashlib.sha256(payload).hexdigest()
    path = tmp_path / f"{digest}.pdf"
    path.write_bytes(payload)

    [document] = [
        obj
        for obj in spool_article_objects(
            article, tmp_path, asset_paths={url: (path, "application/pdf")}
        )
        if obj.kind == "asset"
    ]

    assert document.filename == "05版 (39).pdf"


def test_context_titles_accept_a_valid_list_label_without_plain_dt_text(tmp_path):
    url = ROOT + "files/guide.pdf"
    html = _html(urls=[]).replace(
        "</article>",
        f'<dl><dt><a href="{ROOT}revisions/2013">2013版</a></dt>'
        f'<dd><ul><li>数学专业 <a href="{url}">指南.pdf</a></li></ul></dd></dl></article>',
    )
    article = extract_page(URL, html, "text/html", "news").article
    payload = b"%PDF-context-without-dt"
    digest = hashlib.sha256(payload).hexdigest()
    path = tmp_path / f"{digest}.pdf"
    path.write_bytes(payload)

    [document] = [
        obj
        for obj in spool_article_objects(
            article, tmp_path, asset_paths={url: (path, "application/pdf")}
        )
        if obj.kind == "asset"
    ]

    assert document.filename == "数学专业 - 指南.pdf"


def test_context_titles_ignore_comments_and_nonvisible_text(tmp_path):
    url = ROOT + "files/guide.pdf"
    html = _html(urls=[]).replace(
        "</article>",
        f"<ul><li><!-- fake institution --> <script>script label</script>"
        f'<style>style label</style>真实院系 <a href="{url}">指南.pdf</a></li></ul></article>',
    )
    article = extract_page(URL, html, "text/html", "news").article
    payload = b"%PDF-visible-context"
    digest = hashlib.sha256(payload).hexdigest()
    path = tmp_path / f"{digest}.pdf"
    path.write_bytes(payload)

    [document] = [
        obj
        for obj in spool_article_objects(
            article, tmp_path, asset_paths={url: (path, "application/pdf")}
        )
        if obj.kind == "asset"
    ]

    assert document.filename == "真实院系 - 指南.pdf"


def test_context_titles_skip_one_file_with_multiple_list_names(tmp_path):
    url = ROOT + "files/shared-guide.pdf"
    html = _html(urls=[]).replace(
        "</article>",
        f"""<ul>
          <li>复旦大学 <a href="{url}">申请指南.pdf</a></li>
          <li>上海交通大学 <a href="{url}">申请指南.pdf</a></li>
        </ul></article>""",
    )
    article = extract_page(URL, html, "text/html", "news").article
    payload = b"%PDF-shared-context"
    digest = hashlib.sha256(payload).hexdigest()
    path = tmp_path / f"{digest}.pdf"
    path.write_bytes(payload)

    [document] = [
        obj
        for obj in spool_article_objects(
            article, tmp_path, asset_paths={url: (path, "application/pdf")}
        )
        if obj.kind == "asset"
    ]

    assert document.filename == path.name


def test_version_table_names_only_duplicate_code_named_files(tmp_path):
    urls = {
        "13": [ROOT + "uploads/1001.pdf"],
        "08": [ROOT + "uploads/1004.pdf", ROOT + "uploads/1005.pdf"],
        "06": [ROOT + "uploads/1006.pdf"],
        "05": [ROOT + "uploads/1007.pdf"],
        "21": [ROOT + "uploads/可读修订方案.pdf"],
        "20": [ROOT + "uploads/可读修订方案20.pdf"],
        "123": [ROOT + "uploads/1008.pdf"],
    }
    html = f"""<table>
      <tr><th>版本</th><th>修订方案</th><th>其他文件</th></tr>
      <tr><td>21</td><td><a href="{urls["21"][0]}">修订方案.pdf</a></td>
          <td><a href="{ROOT}uploads/2001.pdf">修订方案.pdf</a></td></tr>
      <tr><td>20</td><td><a href="{urls["20"][0]}">修订方案.pdf</a></td>
          <td><a href="{ROOT}uploads/2002.pdf">修订方案.pdf</a></td></tr>
      <tr><td>13</td><td><a href="{urls["13"][0]}">修订方案.pdf</a></td>
          <td><a href="{ROOT}uploads/2003.pdf">修订方案.pdf</a>
              <a href="{ROOT}uploads/2004.pdf">附加文件.pdf</a></td></tr>
      <tr><td>08</td><td><a href="{urls["08"][0]}">修订方案.pdf</a></td>
          <td rowspan="3"><a href="{urls["08"][1]}">修订方案.pdf</a></td></tr>
      <tr><td>06</td><td><a href="{urls["06"][0]}">修订方案.pdf</a></td></tr>
      <tr><td>05</td><td><a href="{urls["05"][0]}">修订方案.pdf</a></td></tr>
      <tr><td>123</td><td><a href="{urls["123"][0]}">修订方案.pdf</a></td>
          <td><a href="{ROOT}uploads/2005.pdf">附加文件.pdf</a></td></tr>
    </table>"""
    article = extract_page(
        URL, _html(urls=[]).replace("</article>", html + "</article>"), "text/html", "news"
    ).article
    payloads = {
        url: f"%PDF-version-{index}".encode()
        for index, url in enumerate(
            url for urls_for_version in urls.values() for url in urls_for_version
        )
    }
    payloads.update(
        {ROOT + f"uploads/200{index}.pdf": f"%PDF-extra-{index}".encode() for index in range(1, 6)}
    )
    paths = {}
    for url, payload in payloads.items():
        digest = hashlib.sha256(payload).hexdigest()
        name = (
            "可读修订方案.pdf"
            if url.endswith("/可读修订方案.pdf")
            else "可读修订方案20.pdf"
            if url.endswith("/可读修订方案20.pdf")
            else f"{digest}.pdf"
        )
        path = tmp_path / name
        path.write_bytes(payload)
        paths[url] = (path, "application/pdf")

    files = {
        obj.source_url: obj
        for obj in spool_article_objects(article, tmp_path, asset_paths=paths)
        if obj.kind == "asset"
    }

    assert files[urls["13"][0]].filename == "13 - 修订方案.pdf"
    assert files[urls["08"][0]].filename == "08 - 修订方案.pdf"
    assert files[urls["06"][0]].filename == "06 - 修订方案.pdf"
    assert files[urls["05"][0]].filename == "05 - 修订方案.pdf"
    assert files[urls["08"][1]].filename == paths[urls["08"][1]][0].name
    assert files[ROOT + "uploads/2003.pdf"].filename == paths[ROOT + "uploads/2003.pdf"][0].name
    assert files[urls["123"][0]].filename == paths[urls["123"][0]][0].name
    assert files[urls["21"][0]].filename == "可读修订方案.pdf"
    assert files[urls["20"][0]].filename == "可读修订方案20.pdf"


def test_malformed_nonasset_links_do_not_abort_attachment_titles(tmp_path):
    valid = ROOT + "uploads/4001.pdf"
    table = f"""<table>
      <tr><th>版本</th><th>修订方案</th></tr>
      <tr><td>05</td><td><a href="{valid}">修订方案.pdf</a></td></tr>
      <tr><td>06</td><td><a href="{ROOT}uploads/4002.pdf">修订方案.pdf</a></td></tr>
    </table>
    <a href="mailto:docs@example.edu">联系我们</a>
    <a href="http://[">失效链接</a>
    <a href="https://example.edu:bad/file.pdf">另一失效链接</a>"""
    article = extract_page(
        URL, _html(urls=[]).replace("</article>", table + "</article>"), "text/html", "news"
    ).article
    payloads = {valid: b"%PDF-valid-4001", ROOT + "uploads/4002.pdf": b"%PDF-valid-4002"}
    paths = {}
    for url, payload in payloads.items():
        digest = hashlib.sha256(payload).hexdigest()
        path = tmp_path / f"{digest}.pdf"
        path.write_bytes(payload)
        paths[url] = (path, "application/pdf")

    files = {
        obj.source_url: obj
        for obj in spool_article_objects(article, tmp_path, asset_paths=paths)
        if obj.kind == "asset"
    }

    assert files[valid].filename == "05 - 修订方案.pdf"


def test_school_table_names_only_repeated_unmerged_material_links(tmp_path):
    first, second, merged, repeated = (
        ROOT + "uploads/2013c9fd.doc",
        ROOT + "uploads/2013c9hit.doc",
        ROOT + "uploads/2013c9merged.doc",
        ROOT + "uploads/2013c9shared.doc",
    )
    table = f"""<table>
      <tr><th>学校</th><th>接收专业</th><th>接收年级</th><th>接收人数</th></tr>
      <tr><td>复旦大学</td><td><p><a href="{first}">接收专业相关材料</a></p></td><td>大二</td><td>16人</td></tr>
      <tr><td>哈尔滨工业大学</td><td><p><a href="{second}">接收专业相关材料</a></p></td><td>大二</td><td>40人</td></tr>
      <tr><td>南京大学</td><td colspan="2"><p><a href="{merged}">接收专业相关材料</a></p></td><td>40人</td></tr>
      <tr><td>浙江大学</td><td><p><a href="{repeated}">接收专业相关材料</a></p></td><td>大二</td><td>40人</td></tr>
      <tr><td>西安交通大学</td><td><p><a href="{repeated}">接收专业相关材料</a></p></td><td>大二</td><td>40人</td></tr>
    </table>"""
    article = extract_page(
        URL, _html(urls=[]).replace("</article>", table + "</article>"), "text/html", "news"
    ).article
    payloads = {
        first: b"%DOC-school-first",
        second: b"%DOC-school-second",
        merged: b"%DOC-school-merged",
        repeated: b"%DOC-school-repeated",
    }
    paths = {}
    for url, payload in payloads.items():
        digest = hashlib.sha256(payload).hexdigest()
        path = tmp_path / f"{digest}.doc"
        path.write_bytes(payload)
        paths[url] = (path, "application/msword")

    files = {
        obj.source_url: obj
        for obj in spool_article_objects(article, tmp_path, asset_paths=paths)
        if obj.kind == "asset"
    }

    assert files[first].filename == "复旦大学 - 接收专业相关材料.doc"
    assert files[second].filename == "哈尔滨工业大学 - 接收专业相关材料.doc"
    assert files[merged].filename == paths[merged][0].name
    assert files[repeated].filename == paths[repeated][0].name


@pytest.mark.parametrize(
    "table",
    [
        '<table><tr><th>学年</th><th>修订方案</th></tr><tr><td>05</td><td><a href="/uploads/3001.pdf">修订方案.pdf</a></td></tr><tr><td>06</td><td><a href="/uploads/3002.pdf">修订方案.pdf</a></td></tr></table>',
        '<table><tr><th>版本</th><th>修订方案</th></tr><tr><td>05</td><td><a href="/uploads/3001.pdf">修订方案.pdf</a></td></tr><tr><td>05</td><td><a href="/uploads/3002.pdf">修订方案.pdf</a></td></tr></table>',
        '<table><tr><th>版本</th><th>修订方案</th></tr><tr><td>05</td><td rowspan="9"><a href="/uploads/3001.pdf">修订方案.pdf</a></td></tr><tr><td>06</td></tr></table>',
        '<table><tr><th>版本</th><th>修订方案</th><th>其他</th><th>附加</th></tr><tr><td>05</td><td>x</td><td rowspan="2">占位</td><td>x</td></tr><tr><td>06</td><td colspan="2"><a href="/uploads/3001.pdf">修订方案.pdf</a></td><td>x</td></tr><tr><td>08</td><td><a href="/uploads/3002.pdf">修订方案.pdf</a></td><td>x</td><td>x</td></tr></table>',
        '<table><tr><th>版本</th><th>修订方案</th></tr><tr><td>05</td><td colspan="999999999"><a href="/uploads/3001.pdf">修订方案.pdf</a></td></tr><tr><td>06</td><td><a href="/uploads/3002.pdf">修订方案.pdf</a></td></tr></table>',
        '<table><tr><th>版本</th><th>修订方案</th></tr><tr><td>05</td><td rowspan="2"><a href="/uploads/3001.pdf">修订方案.pdf</a></td></tr><tr><td>06</td></tr><tr><td>08</td><td><a href="/uploads/3002.pdf">修订方案.pdf</a></td></tr></table>',
    ],
)
def test_version_table_skips_wrong_headers_duplicate_versions_and_bad_spans(tmp_path, table):
    article = extract_page(
        URL, _html(urls=[]).replace("</article>", table + "</article>"), "text/html", "news"
    ).article
    urls = [ROOT + "uploads/3001.pdf", ROOT + "uploads/3002.pdf"]
    paths = {}
    for index, url in enumerate(urls):
        payload = f"%PDF-version-invalid-{index}".encode()
        digest = hashlib.sha256(payload).hexdigest()
        path = tmp_path / f"{digest}.pdf"
        path.write_bytes(payload)
        paths[url] = (path, "application/pdf")

    files = [
        obj
        for obj in spool_article_objects(article, tmp_path, asset_paths=paths)
        if obj.kind == "asset"
    ]

    assert all(obj.filename == obj.local_path.rsplit("/", 1)[-1] for obj in files)


def test_duplicate_vsb_names_keep_existing_behavior(tmp_path):
    first = ROOT + "__local/0/CE/13/0123456789ABCDEF0123456789A_89ABCDEF_1.pdf?e=.pdf"
    second = ROOT + "__local/0/CE/13/0123456789ABCDEF0123456789A_89ABCDEF_2.pdf?e=.pdf"
    html = f"""<form name="_newscontent_fromname"><div id="vsb_content" class="yyy">
      <div class="v_news_content"><p>报名材料请见文末附件，请参加的同学提前准备所需材料。</p>
      <p>提交申请前请仔细阅读报名流程，及时与负责老师联系确认。</p></div>
      <a class="appendix" href="{first}">报名表.pdf</a>
      <a class="appendix" href="{second}">报名表.pdf</a>
    </div></form>"""
    article = extract_page(URL, html, source_id="news").article
    paths = {}
    for index, url in enumerate((first, second)):
        payload = f"%PDF-vsb-{index}".encode()
        digest = hashlib.sha256(payload).hexdigest()
        path = tmp_path / f"{digest}.pdf"
        path.write_bytes(payload)
        paths[url] = (path, "application/pdf")

    files = {
        obj.source_url: obj
        for obj in spool_article_objects(article, tmp_path, asset_paths=paths)
        if obj.kind == "asset"
    }

    assert files[first].filename == "报名表.pdf"
    assert files[second].filename == "报名表.pdf"


@pytest.mark.parametrize(
    "instruction",
    [
        "请下载",
        "请填写",
        "请查看",
        "点击",
        "详见",
        "本文",
        "以下为",
        "院系荐购电子资源请使用校电子签章平台",
        "参会者需要自备笔记本电脑并充好电，并需要提前熟悉SciFinder的基础功能",
        "提交申请：下载",
    ],
)
def test_context_titles_reject_instruction_text_when_dt_has_only_linked_version(
    tmp_path, instruction
):
    url = ROOT + "files/guide.pdf"
    html = _html(urls=[]).replace(
        "</article>",
        f'<dl><dt><a href="{ROOT}revisions/2013">2013版</a></dt>'
        f'<dd><ul><li>{instruction} <a href="{url}">指南.pdf</a></li></ul></dd></dl></article>',
    )
    article = extract_page(URL, html, "text/html", "news").article
    payload = b"%PDF-instruction"
    digest = hashlib.sha256(payload).hexdigest()
    path = tmp_path / f"{digest}.pdf"
    path.write_bytes(payload)

    [document] = [
        obj
        for obj in spool_article_objects(
            article, tmp_path, asset_paths={url: (path, "application/pdf")}
        )
        if obj.kind == "asset"
    ]

    assert document.filename == path.name


@pytest.mark.parametrize(
    "body",
    [
        '<ul><li>交流院校</li><li><a href="/files/guide.pdf">指南.pdf</a></li></ul>',
        '<div><dt>课程培养方案</dt><dd><a href="/files/guide.pdf">指南.pdf</a></dd></div>',
        '<div><dt><a href="/files/guide.pdf">课程培养方案.pdf</a></dt></div>',
        '<div><td><a href="/files/guide.pdf">课程培养方案.pdf</a></td></div>',
        '<dl><dt><a href="/files/title.pdf">课程培养方案</a></dt><dd><a href="/files/guide.pdf">指南.pdf</a></dd></dl>',
        '<dl><dt>课程培养方案</dt><dd><a href="/files/guide.pdf">下载</a><a href="/files/other.pdf">下载</a></dd></dl>',
        '<dl><dt>课程培养方案</dt><dd><a href="/files/guide.pdf">同名指南.pdf</a><a href="/files/other.pdf">同名指南.pdf</a></dd></dl>',
    ],
)
def test_context_titles_skip_unowned_or_ambiguous_downloads(tmp_path, body):
    article = extract_page(
        URL, _html(urls=[]).replace("</article>", body + "</article>"), "text/html", "news"
    ).article
    paths = {}
    for index, url in enumerate((ROOT + "files/guide.pdf", ROOT + "files/other.pdf")):
        payload = f"%PDF-context-{index}".encode()
        digest = hashlib.sha256(payload).hexdigest()
        path = tmp_path / f"{digest}.pdf"
        path.write_bytes(payload)
        paths[url] = (path, "application/pdf")

    files = [
        obj
        for obj in spool_article_objects(article, tmp_path, asset_paths=paths)
        if obj.kind == "asset"
    ]

    assert {obj.sha256: obj.filename for obj in files} == {
        path[0].stem: path[0].name for path in paths.values()
    }


def test_vsb_appendix_names_apply_only_to_the_exact_archived_url(tmp_path):
    base = ROOT + "__local/0/CE/13/0123456789ABCDEF0123456789A_89ABCDEF_"
    named, unarchived, unrelated = (base + f"{i}.pdf?e=.pdf" for i in range(3))
    html = f"""<title>报名通知</title><form name="_newscontent_fromname">
      <div id="vsb_content" class="yyy">
        <div class="v_news_content"><p>报名材料请见文末附件，请参加的同学提前准备所需材料。</p>
          <p>提交申请前请仔细阅读报名流程，及时与负责老师联系确认。</p></div>
        <a class="appendix" href="{named}">2、报名表.pdf</a>
        <a class="appendix" href="{unarchived}">申请须知.pdf</a>
      </div></form>"""
    article = extract_page(URL, html, source_id="news").article
    assert article is not None
    paths = {}
    for url, data in ((named, b"%PDF-first"), (unrelated, b"%PDF-third")):
        path = tmp_path / (hashlib.sha256(data).hexdigest() + ".pdf")
        path.write_bytes(data)
        paths[url] = (path, "application/pdf")

    item, manifests = spool_publication(article, tmp_path, asset_paths=paths)

    assert {o.source_url: o.filename for o in item.objects if o.kind == "asset"} == {
        named: "2、报名表.pdf",
        unrelated: paths[unrelated][0].name,
    }
    assert {o.source_url: o.local_path for o in manifests if o.kind == "asset"} == {
        url: str(path) for url, (path, _) in paths.items()
    }
    assert "报名表.pdf" not in article.body_markdown
    assert "attachmentAliases" not in item.raw_metadata


@pytest.mark.parametrize(
    "case", ["competing_url", "competing_label", "existing", "query", "suffix"]
)
def test_vsb_appendix_names_respect_conflicts_and_archive_hints(tmp_path, case):
    base = ROOT + "__local/0/CE/13/0123456789ABCDEF0123456789A_89ABCDEF_"
    first, alias = (base + f"{i}.pdf?e=.pdf" for i in range(2))
    second = ""
    if case == "competing_url":
        second = f'<a class="appendix" href="{alias}">另一名称.pdf</a>'
    elif case == "competing_label":
        second = f'<a class="appendix" href="{first}">另一名称.pdf</a>'
    html = f"""<title>报名通知</title><form name="_newscontent_fromname">
      <div id="vsb_content" class="yyy">
        <div class="v_news_content"><p>报名材料请见文末附件，请参加的同学提前准备所需材料。</p>
          <p>提交申请前请仔细阅读报名流程，及时与负责老师联系确认。</p></div>
        <a class="appendix" href="{first}">报名表.pdf</a>{second}
      </div></form>"""
    article = extract_page(URL, html).article
    assert article is not None
    assert "报名表.pdf" in article.raw_metadata["vsbAppendixTitles"][first]
    data = b"%PDF-shared"
    stem = "已有名称" if case == "existing" else hashlib.sha256(data).hexdigest()
    suffix = ".doc" if case == "suffix" else ".pdf"
    path = tmp_path / (stem + suffix)
    path.write_bytes(data)
    archive_url = first + "&utm_medium=other" if case == "query" else first
    paths = {archive_url: (path, "application/pdf")}
    if case == "competing_url":
        paths[alias] = paths[archive_url]

    [asset] = [
        o for o in spool_article_objects(article, tmp_path, asset_paths=paths) if o.kind == "asset"
    ]
    assert asset.filename == path.name


@pytest.mark.parametrize(
    "case",
    [
        "complete",
        "legacy",
        "partial",
        "mixed",
        "wrong_url",
        "duplicate_url",
        "duplicate_name",
        "alias",
        "existing_name",
        "existing_order",
        "body_caption",
        "conflict",
        "malformed_order",
    ],
)
def test_vsb_appendix_sort_order_requires_a_complete_verified_snapshot(tmp_path, case):
    base = ROOT + "__local/0/CE/13/0123456789ABCDEF0123456789A_89ABCDEF_"
    first, second, unrelated = (base + f"{i}.pdf?e=.pdf" for i in (2, 1, 3))
    first_label = "2、报名表.pdf"
    second_label = first_label if case == "duplicate_name" else "1、申请表.pdf"
    body_caption = f'<a href="{first}">正文标题.pdf</a>' if case == "body_caption" else ""
    html = f"""<title>报名通知</title><form name="_newscontent_fromname">
      <div id="vsb_content" class="yyy">
        <div class="v_news_content"><p>报名材料请见文末附件，请参加的同学提前准备所需材料。</p>
          <p>提交申请前请仔细阅读报名流程，及时与负责老师联系确认。</p>{body_caption}</div>
        <a class="appendix" href="{first}">{first_label}</a>
        <a class="appendix" href="{second}">{second_label}</a>
      </div></form>"""
    article = extract_page(URL, html, source_id="news").article
    assert article is not None
    # Both the store and wire serializer sort the metadata dictionary keys.
    article.raw_metadata = json.loads(json.dumps(article.raw_metadata, sort_keys=True))
    assert list(article.raw_metadata["vsbAppendixTitles"]) == [second, first]
    assert article.raw_metadata["vsbAppendixOrder"] == [first, second]
    if case == "legacy":
        article.raw_metadata.pop("vsbAppendixOrder")
    elif case == "duplicate_url":
        article.raw_metadata["vsbAppendixOrder"] = [first, first]
    elif case == "conflict":
        article.raw_metadata["vsbAppendixTitles"][first].append("相冲突名称.pdf")
    elif case == "malformed_order":
        article.raw_metadata["vsbAppendixOrder"] = [first, [second]]

    data = {first: b"%PDF-first", second: b"%PDF-second"}
    if case == "partial":
        del data[second]
    elif case == "mixed":
        data[unrelated] = b"%PDF-unrelated"
    elif case == "wrong_url":
        data[unrelated] = data.pop(second)
    elif case == "alias":
        data[unrelated] = data[first]
    paths = {}
    for url, body in data.items():
        stem = (
            "已有名称"
            if case == "existing_name" and url == first
            else hashlib.sha256(body).hexdigest()
        )
        path = tmp_path / (stem + ".pdf")
        path.write_bytes(body)
        paths[url] = (path, "application/pdf")

    def spool_with_existing_order(*args, **kwargs):
        item = spool_file(*args, **kwargs)
        if case == "existing_order" and item.source_url == second:
            return item.model_copy(update={"sort_order": 7})
        return item

    with patch("ustc_crawler.sync.outbox.spool_file", side_effect=spool_with_existing_order):
        item, _ = spool_publication(article, tmp_path, asset_paths=paths)
    orders = {
        o.source_url: o.sort_order
        for o in item.objects
        if o.kind == "asset" and o.sort_order is not None
    }
    expected = {first: 0, second: 1} if case == "complete" else {}
    if case == "existing_order":
        expected = {second: 7}
    assert orders == expected


def test_webplus_metadata_cannot_choose_the_extension_or_overwrite_a_local_name(tmp_path):
    urls = [ROOT + f"_upload/article/files/{i}.docx" for i in range(3)]
    links = "".join(
        f"""<a href="{url}" sudyfile-attr="{{'title':'课程申请表.docx'}}"></a>""" for url in urls
    )
    article = extract_page(
        URL, _html(urls=[]).replace("</article>", links + "</article>"), "text/html", "news"
    ).article
    paths = {}
    for url, suffix in zip(urls, (".doc", ".xls", ".docx"), strict=True):
        data = url.encode()
        stem = "自定义标题" if suffix == ".docx" else hashlib.sha256(data).hexdigest()
        path = tmp_path / (stem + suffix)
        path.write_bytes(data)
        paths[url] = (path, "application/octet-stream")
    files = {
        o.source_url: o
        for o in spool_article_objects(article, tmp_path, asset_paths=paths)
        if o.kind == "asset"
    }
    assert files[urls[0]].filename == "课程申请表.doc"
    assert files[urls[1]].filename == paths[urls[1]][0].name
    assert files[urls[2]].filename == "自定义标题.docx"
    assert all(f.local_path == str(paths[url][0]) for url, f in files.items())


@pytest.mark.parametrize(
    "unsafe_title",
    ["../其他.pdf", "目录／材料.pdf", "材料:说明.pdf", "C：材料.pdf", "ｈｔｔｐｓ：材料.pdf"],
)
def test_webplus_wrapper_title_belongs_to_its_own_verified_file(tmp_path, unsafe_title):
    base = ROOT + "_upload/article/files/"
    wrapper, child, captioned, conflicting, unsafe = [
        f"{base}{name}.pdf" for name in ("wrapper", "child", "captioned", "conflicting", "unsafe")
    ]
    body = f"""
        <a href="{wrapper}" sudyfile-attr="{{'title':'附件：学生“报名”说明.pdf'}}"><span>
          <a href="{child}">报名表.pdf</a>
        </span></a>
        <a href="{captioned}" sudyfile-attr="{{'title':'旧材料.pdf'}}">
          <span>正式材料.pdf</span><a href="{child}">报名表.pdf</a>
        </a>
        <a href="{conflicting}" sudyfile-attr="{{'title':'备选材料.pdf'}}">
          <a href="{conflicting}">审定材料.pdf</a>
        </a>
        <a href="{unsafe}" sudyfile-attr="{{'title':'{unsafe_title}'}}">
          <a href="{child}">报名表.pdf</a>
        </a>
    """
    article = extract_page(
        URL, _html(urls=[]).replace("</article>", body + "</article>"), "text/html", "news"
    ).article
    paths = {}
    for url in (wrapper, child, captioned, conflicting, unsafe):
        data = f"%PDF-{url}".encode()
        path = tmp_path / (hashlib.sha256(data).hexdigest() + ".pdf")
        path.write_bytes(data)
        paths[url] = (path, "application/pdf")
    files = {
        obj.source_url: obj
        for obj in spool_article_objects(article, tmp_path, asset_paths=paths)
        if obj.kind == "asset"
    }
    assert files[wrapper].filename == "附件：学生“报名”说明.pdf"
    for url in (child, captioned, conflicting, unsafe):
        assert files[url].filename == paths[url][0].name
    assert all(obj.local_path == str(paths[url][0]) for url, obj in files.items())


@pytest.mark.parametrize(
    ("attribute_title", "editor_title", "caption", "conflicting_alias", "expected"),
    [
        (
            "科研项目“申报”指南.docx",
            "科研项目“申报”指南.docx",
            " ",
            False,
            "科研项目“申报”指南.docx",
        ),
        ("申报指南.DOCX", "申报指南.docx", "", False, None),
        ("申报指南.docx ", "申报指南.docx", "", False, None),
        ("申报指南.docx", "修订稿.docx", "", False, None),
        ("申报指南.docx", "申报指南.docx", "附件", False, None),
        ("申报指南.docx", "申报指南.docx", '<img src="/file.gif">', False, None),
        ("申报指南.docx", "申报指南.docx", "", True, None),
        ("../申报指南.docx", "../申报指南.docx", "", False, None),
        ("申报清单.xlsx", "申报清单.xlsx", "", False, None),
    ],
)
def test_webplus_empty_anchor_uses_only_agreeing_verified_titles(
    tmp_path, attribute_title, editor_title, caption, conflicting_alias, expected
):
    url = ROOT + "_upload/article/files/document.docx"
    alias = ROOT + "_upload/article/files/same-bytes.docx"
    body = (
        f'<a href="{url}" title="{escape(attribute_title)}" '
        f"sudyfile-attr=\"{{'title':'{escape(editor_title)}'}}\">{caption}</a>"
    )
    if conflicting_alias:
        body += f'<a href="{alias}" title="其他项目指南.docx"></a>'
    article = extract_page(
        URL, _html(urls=[]).replace("</article>", body + "</article>"), "text/html", "news"
    ).article
    original_markdown = article.body_markdown
    data = BytesIO()
    with ZipFile(data, "w") as package:
        package.writestr("[Content_Types].xml", "<Types/>")
        package.writestr("word/document.xml", "<document/>")
    payload = data.getvalue()
    digest = hashlib.sha256(payload).hexdigest()
    path = tmp_path / (digest + ".docx")
    path.write_bytes(payload)
    mime = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    paths = {url: (path, mime)}
    if conflicting_alias:
        paths[alias] = (path, mime)
    objects = spool_article_objects(article, tmp_path, asset_paths=paths)
    [document] = [obj for obj in objects if obj.kind == "asset"]
    assert document.filename == (expected or path.name)
    assert (document.sha256, document.local_path, document.size) == (
        digest,
        str(path),
        len(payload),
    )
    assert article.body_markdown == original_markdown
    if expected:
        assert url not in original_markdown


@pytest.mark.parametrize(
    ("label", "expected"),
    [
        ("/userfiles/files/案例参考.rar", "案例参考.rar"),
        ("/userfiles/files/案例参考.zip", None),
        ("/userfiles/files/../案例参考.rar", None),
        ("/userfiles/files/案例参考.exe.rar", None),
        ("/userfiles/files/隐藏\u202e.rar", None),
        ("/userfiles/files/CON.rar", None),
    ],
)
def test_rar_upload_caption_can_name_only_the_verified_archive(tmp_path, label, expected):
    url = ROOT + "files/42.rar"
    data = _rar4()
    path = tmp_path / (hashlib.sha256(data).hexdigest() + ".rar")
    path.write_bytes(data)
    html = _html(urls=[url]).replace(">附件</a>", f">{label}</a>")
    article = extract_page(URL, html, "text/html", "news").article
    files = spool_article_objects(
        article, tmp_path, asset_paths={url: (path, "application/vnd.rar")}
    )
    [archive] = [x for x in files if x.kind == "asset"]
    assert archive.filename == (expected or path.name)


@pytest.mark.parametrize(
    ("suffix", "caption", "editor_title", "expected"),
    [
        (".rar", "MBA学位申请提交材料(模板).rar", "MBA学位申请提交材料(模板).rar", True),
        (".rar", "MBA学位申请提交材料(模板).rar", None, True),
        (".doc", "2020年硕士研究生招生考试复习大纲（模板）", None, True),
        (".rar", "申请表.RAR", None, True),
        (".pdf", "中国科学技术大学超级计算中心收费标准（试行）-2022-07-15.pdf", None, True),
        (".zip", "培训资料.zip", None, True),
        (".xls", "复试人员名单.xls", None, True),
        (".ppt", "实验室介绍.ppt", None, True),
        (".doc", "三一海外宣传资料 .doc", None, True),
        (".doc", "p20141015_42131321.doc", None, False),
        (".doc", "d20140326_132322222.doc", None, False),
        (".doc", "fujian12.doc", None, False),
        (".pdf", "WechatIMG33.pdf", None, False),
        (".pdf", "2025年报.doc", None, False),
        (".rar", "提交申请材料.rar", "另一个标题.rar", False),
        (".rar", "提交申请材料.rar", "../提交申请材料.rar", False),
        (".rar", "提交申请材料.zip", None, False),
        (".rar", "提交申请材料", None, False),
        (".rar", "点击下载.rar", None, False),
        (".rar", "Click here.rar", None, False),
        (".rar", "模板.rar", None, False),
        (".rar", "模板 .rar", None, False),
        (".rar", "目录/申请表.rar", None, False),
        (".rar", "申请表.exe.rar", None, False),
        (".rar", "申请表\u202e.rar", None, False),
        (".doc", "复习大纲", None, False),
        (".doc", "2020（模板）", None, False),
        (".doc", "复习大纲（模板）.docx", None, False),
    ],
)
def test_verified_caption_names_survive_without_markdown(
    tmp_path, suffix, caption, editor_title, expected
):
    url = ROOT + f"files/7f727818-fd75-42d5-9023-082e4291e79b{suffix}"
    editor = f""" sudyfile-attr="{{'title':'{escape(editor_title)}'}}" """ if editor_title else ""
    anchor = f'<a href="{url}"{editor}>{escape(caption)}</a>'
    article = extract_page(
        URL, _html(urls=[]).replace("</article>", anchor + "</article>"), "text/html", "news"
    ).article
    office = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1document"
    payload, mime = {
        ".rar": (_rar4(), "application/vnd.rar"),
        ".zip": (_zip_file(), "application/zip"),
        ".pdf": (b"%PDF-report", "application/pdf"),
        ".doc": (office, "application/msword"),
        ".xls": (office, "application/vnd.ms-excel"),
        ".ppt": (office, "application/vnd.ms-powerpoint"),
    }[suffix]
    digest = hashlib.sha256(payload).hexdigest()
    path = tmp_path / (digest + suffix)
    path.write_bytes(payload)
    article.body_markdown = ""

    publication, local = spool_publication(article, tmp_path, asset_paths={url: (path, mime)})
    [item] = [obj for obj in publication.objects if obj.kind == "asset"]
    [archived] = [obj for obj in local if obj.kind == "asset"]
    filename = Path(caption).stem.rstrip() + suffix
    assert item.filename == (filename if expected else path.name)
    assert (item.source_url, item.sha256, item.size, item.content_type) == (
        url,
        digest,
        len(payload),
        mime,
    )
    assert archived.local_path == str(path)
    assert not any(obj.kind == "body_markdown" for obj in publication.objects)


@pytest.mark.parametrize(
    ("case", "keeps_caption"),
    [
        ("same-bytes-agree", True),
        ("split-editor-spans", True),
        ("authored-span-space", True),
        ("same-bytes-conflict", False),
        ("same-bytes-conflicting-metadata", False),
        ("duplicate-basename", False),
        ("existing-basename", False),
        ("normalized-url-collision", False),
        ("mismatched-source-extension", False),
        ("nested-anchor", False),
        ("uncorroborated-title", False),
    ],
)
def test_exact_caption_respects_attachment_identity_and_other_names(tmp_path, case, keeps_caption):
    url = ROOT + ("files/first.zip" if case == "mismatched-source-extension" else "files/first.rar")
    alias = (
        url + "?utm_source=example"
        if case == "normalized-url-collision"
        else ROOT + "files/second.rar"
    )
    caption = "正式申请资料.rar"
    payload = _rar4()
    digest = hashlib.sha256(payload).hexdigest()
    path = tmp_path / (digest + ".rar")
    path.write_bytes(payload)
    mime = "application/vnd.rar"
    paths = {url: (path, mime)}
    first = f'<a href="{url}">{caption}</a>'
    second = ""
    if case.startswith("same-bytes"):
        paths[alias] = (path, mime)
        label = "另一名称.rar" if case == "same-bytes-conflict" else caption
        attributes = ' title="另一名称.rar"' if case == "same-bytes-conflicting-metadata" else ""
        second = f'<a href="{alias}"{attributes}>{label}</a>'
    elif case in {"duplicate-basename", "existing-basename", "normalized-url-collision"}:
        data = _rar4(files=2)
        distinct = tmp_path / (
            caption if case == "existing-basename" else hashlib.sha256(data).hexdigest() + ".rar"
        )
        distinct.write_bytes(data)
        paths[alias] = (distinct, mime)
        second = f'<a href="{alias}">{caption}</a>'
    elif case in {"split-editor-spans", "authored-span-space"}:
        lead = "正式 " if case == "authored-span-space" else "正式"
        caption = lead + "申请资料.rar"
        first = f'<a href="{url}"><span>{lead}</span><span>申请资料</span><span>.rar</span></a>'
    elif case == "nested-anchor":
        first = f'<a href="{url}">{caption}<a href="{alias}">附件</a></a>'
    elif case == "uncorroborated-title":
        first = f'<a href="{url}" title="另一名称.rar">{caption}</a>'
    article = extract_page(
        URL,
        _html(urls=[]).replace("</article>", first + second + "</article>"),
        "text/html",
        "news",
    ).article

    publication, _ = spool_publication(article, tmp_path, asset_paths=paths)
    objects = {obj.sha256: obj for obj in publication.objects if obj.kind == "asset"}
    assert objects[digest].filename == (caption if keeps_caption else path.name)
    if case in {"duplicate-basename", "existing-basename", "normalized-url-collision"}:
        assert objects[hashlib.sha256(data).hexdigest()].filename == distinct.name


@pytest.mark.parametrize(
    ("title", "caption", "role", "suffix"),
    [
        (
            "关于举办2022年第十五届中国科大-香港城大博士生在线学术论坛的通知",
            "Attachment.rar",
            "附件",
            ".rar",
        ),
        (
            "2020年中国科学技术大学—香港城市大学联合培养博士研究生项目（A类） 报名须知",
            "申请材料.rar",
            "申请材料",
            ".rar",
        ),
        ("联合培养博士研究生报名须知", "申请材料.rar", "申请材料", ".RAR"),
    ],
)
def test_single_gradschool_archive_keeps_the_notice_title(tmp_path, title, caption, role, suffix):
    base = "https://gradschool.ustc.edu.cn"
    url = f"{base}/static/upload/article/ueditor/2023/abcdef{suffix}"
    body = f'<a href="{url}" title="{caption}"><span>{caption}</span></a>'
    source_page = "http://gradschool.ustc.edu.cn/article/2675"
    article = extract_page(
        source_page,
        _html(title=title, urls=[]).replace("</article>", body + "</article>"),
        "text/html",
        "gradschool",
    ).article
    assert article.url == f"{base}/article/2675"
    assert article.source_page_url == source_page
    article.body_markdown = ""
    data = _rar4()
    digest = hashlib.sha256(data).hexdigest()
    path = tmp_path / (digest + suffix)
    path.write_bytes(data)

    publication, _ = spool_publication(
        article, tmp_path, asset_paths={url: (path, "application/vnd.rar")}
    )
    [asset] = [obj for obj in publication.objects if obj.kind == "asset"]
    assert asset.filename == title + " - " + role + suffix
    assert (asset.source_url, asset.sha256, asset.size, asset.content_type) == (
        url,
        digest,
        len(data),
        "application/vnd.rar",
    )
    assert not any(obj.kind == "body_markdown" for obj in publication.objects)


@pytest.mark.parametrize(
    "case",
    [
        "wrong-source",
        "wrong-article-host",
        "wrong-source-page-host",
        "wrong-source-page-path",
        "wrong-archive-host",
        "http-archive-link",
        "different-upload-path",
        "another-archived-file",
        "another-unarchived-file",
        "same-file-alias",
        "conflicting-title",
        "conflicting-caption",
        "download-metadata",
        "meaningful-stored-name",
        "meaningful-caption",
        "unsafe-notice-title",
        "mismatched-mime",
        "non-rar",
    ],
)
def test_gradschool_archive_title_requires_unambiguous_evidence(tmp_path, case):
    base = "https://gradschool.ustc.edu.cn"
    upload = f"{base}/static/upload/article/ueditor"
    if case == "wrong-archive-host":
        upload = ROOT + "static/upload/article/ueditor"
    elif case == "different-upload-path":
        upload = f"{base}/other"
    suffix = ".zip" if case == "non-rar" else ".rar"
    url = f"{upload}/abcdef{suffix}"
    source = "another-source" if case == "wrong-source" else "gradschool"
    page = URL if case == "wrong-article-host" else f"{base}/article/1234"
    title = "联合培养博士研究生报名须知"
    caption = "博士研究生申请指南.rar" if case == "meaningful-caption" else ("申请材料" + suffix)
    title_attr = "旧版本.rar" if case == "conflicting-title" else caption
    download = ' download="另一个存档.rar"' if case == "download-metadata" else ""
    href = url.replace("https:", "http:", 1) if case == "http-archive-link" else url
    body = f'<a href="{href}" title="{title_attr}"{download}>{caption}</a>'
    data, mime = (
        (_zip_file(), "application/zip") if case == "non-rar" else (_rar4(), "application/vnd.rar")
    )
    if case == "mismatched-mime":
        mime = "application/octet-stream"
    digest = hashlib.sha256(data).hexdigest()
    filename = "申请指南正式稿.rar" if case == "meaningful-stored-name" else digest + suffix
    path = tmp_path / filename
    path.write_bytes(data)
    paths = {url: (path, mime)}
    if case in {"another-archived-file", "another-unarchived-file", "same-file-alias"}:
        other = f"{upload}/second.rar"
        body += f'<a href="{other}">附件</a>'
        if case == "another-archived-file":
            distinct = _rar4(files=2)
            second_path = tmp_path / (hashlib.sha256(distinct).hexdigest() + ".rar")
            second_path.write_bytes(distinct)
            paths[other] = (second_path, mime)
        elif case == "same-file-alias":
            paths[other] = (path, mime)
    elif case == "conflicting-caption":
        body += f'<a href="{url}" title="正式手册.rar">正式手册.rar</a>'
    article = extract_page(
        page,
        _html(title=title, urls=[]).replace("</article>", body + "</article>"),
        "text/html",
        source,
    ).article
    if case == "unsafe-notice-title":
        article.title = "目录/博士项目报名须知"
    elif case == "wrong-source-page-host":
        article.source_page_url = ROOT + "article/1234"
    elif case == "wrong-source-page-path":
        article.source_page_url = f"{base}/article/5678"

    publication, _ = spool_publication(article, tmp_path, asset_paths=paths)
    asset = next(obj for obj in publication.objects if obj.sha256 == digest)
    expected = (
        filename
        if case in {"meaningful-stored-name", "conflicting-title", "conflicting-caption"}
        else caption
    )
    assert asset.filename == expected


def test_webplus_fallback_ignores_ambiguous_unsafe_or_unrelated_names(tmp_path):
    base = ROOT + "_upload/article/files/"
    paths = {}
    anchors = []
    for index, (name, label) in enumerate(
        [
            ("../其他.pdf", ""),
            ("表格.exe.pdf", ""),
            ("隐藏\u202e.pdf", ""),
            ("错配.xlsx", ""),
            ("附件1.pdf", ""),
            ("旧文件名.pdf", "正式课程说明.pdf"),
            ("CON.pdf", ""),
            ("202303.pdf", ""),
            ("原稿.pdf", ""),
            ("修订版.pdf", ""),
        ]
    ):
        url = base + f"{index}.pdf"
        # The last two URLs point at the same archived bytes.
        data = f"%PDF-{min(index, 8)}".encode()
        path = tmp_path / (hashlib.sha256(data).hexdigest() + ".pdf")
        path.write_bytes(data)
        paths[url] = (path, "application/pdf")
        anchors.append(f"""<a href="{url}" sudyfile-attr="{{'title':'{name}'}}">{label}</a>""")
    # A title on an unrelated URL with an identical basename cannot be borrowed.
    anchors.append(
        """<a href="https://other.example.test/0.pdf" sudyfile-attr="{'title':'说明.pdf'}"></a>"""
    )
    article = extract_page(
        URL,
        _html(urls=[]).replace("</article>", "".join(anchors) + "</article>"),
        "text/html",
        "news",
    ).article
    files = [
        o for o in spool_article_objects(article, tmp_path, asset_paths=paths) if o.kind == "asset"
    ]
    assert len(files) == 9
    assert all(f.filename == f.sha256 + ".pdf" for f in files)


def test_markdown_escapes_spaces_without_changing_the_document_key(make_store):
    store = make_store()
    path = "dl/EndNote X7基本功能介绍.pdf"
    url = ROOT + path
    link = f'<a href="/{path}">EndNote X7基本功能介绍</a>'
    html = _html(urls=[]).replace("</article>", link + "</article>")
    article = extract_page(URL, html, "text/html", "news").article
    links = article_document_urls(article, {url})
    assert links == {url}
    store.save_asset(url=url, source_url=URL, body=b"%PDF-lecture", mime_type="application/pdf")
    store.save_article_and_enqueue_for_sync(article, document_urls=links)
    item = _batch(store, "lecture").items[0]
    assert [o.source_url for o in item.objects if o.kind == "asset"] == [url]
    body = next(o for o in item.objects if o.kind == "body_markdown")
    assert body.sha256 == hashlib.sha256(article.body_markdown.encode()).hexdigest()
    rendered = MarkdownIt("commonmark").render(article.body_markdown)
    assert ">EndNote X7基本功能介绍</a>" in rendered
    assert 'href="https://news.example.test/dl/EndNote%20X7' in rendered


def test_same_document_keeps_all_public_urls_with_one_upload(make_store, make_source_config):
    store = make_store()
    first, different = DOCUMENTS
    duplicate = ROOT + "second-location/guide.pdf"
    private = ROOT + "private/guide.pdf"
    article = extract_page(
        URL, _html(urls=[duplicate, first, different, private]), "text/html", "news"
    ).article
    _save(store, first)
    _save(store, different)
    store.save_article_and_enqueue_for_sync(
        article, document_urls={first, duplicate, different, private}
    )
    initial = _batch(store, "original").items[0]
    assert "attachmentAliases" not in (initial.raw_metadata or {})
    IngestionOutbox(store.database).mark_batch("original", status="acked")

    for url, mode in [(private, "login_required"), (duplicate, "public")]:
        store.save_asset(
            url=url,
            source_url=URL,
            body=DOCUMENTS[first],
            mime_type="application/pdf",
            access_mode=mode,
            refresh_publications=True,
        )
    assert _resume(store, make_source_config(seed_urls=[]))["attachment_updates"] == 1
    updated = _batch(store, "aliases").items[0]
    assert updated.objects == initial.objects
    assert [o.source_url for o in updated.objects if o.kind == "asset"] == [first, different]
    assert updated.revision_hash != initial.revision_hash
    assert updated.raw_metadata["attachmentAliases"] == {
        duplicate: hashlib.sha256(DOCUMENTS[first]).hexdigest()
    }
    IngestionOutbox(store.database).mark_batch("aliases", status="acked")
    # Re-extraction and a deferred snapshot must converge to the very same event.
    store.save_article_and_enqueue_for_sync(
        article, document_urls={first, different, duplicate, private}
    )
    assert _batch(store, "again") is None
    assert "attachmentAliases" not in article.raw_metadata
    assert store.enqueue_article_for_sync(article) == IngestionOutbox.event_id(updated)


def test_current_document_links_exclude_navigation_and_survive_shared_downloads(
    make_store, make_source_config
):
    store = make_store()
    canonical = ROOT + "info/1001/23502.htm"
    other = ROOT + "info/1001/23503.htm"
    doc, menu = DOCUMENTS
    html = _html(urls=[doc]).replace("<body>", f'<body><nav><a href="{menu}">办事指南</a></nav>')
    page = extract_page(URL, html, "text/html", "news")
    assert set(page.links) == {doc, menu}
    links = article_document_urls(page.article, set(page.links))
    assert links == {doc}
    page.article.url = canonical
    store.save_article_and_enqueue_for_sync(page.article, document_urls=links)
    also = extract_page(other, _html("实验室参观材料补充通知", [doc]), "text/html", "news").article
    store.save_article_and_enqueue_for_sync(also, document_urls=links)
    _save(store, menu)
    _save(store, doc)
    assert store.pending_article_assets(limit=1) == {canonical: {doc}}
    assert store.pending_article_assets(canonical, limit=1) == {other: {doc}}
    resumed = _resume(store, make_source_config(seed_urls=[]))
    assert resumed["errors"] == 0
    assert resumed["attachment_updates"] == 2
    assert store.pending_article_assets() == {}
    batch = _batch(store, "shared")
    assert {item.canonical_url for item in batch.items} == {canonical, other}
    for item in batch.items:
        assert [o.source_url for o in item.objects if o.kind == "asset"] == [doc]
    with closing(DashboardStore(store.db_path, store.data_dir)) as dashboard:
        assert set(dashboard.article_attachments(dashboard.article(other))) == {doc}
    # A later revision removes the document. The legacy source_url must not add it back.
    revised = extract_page(URL, _html("实验室参观最新通知", []), "text/html", "news").article
    revised.url = canonical
    store.save_article_and_enqueue_for_sync(revised, document_urls=set())
    _save(store, doc)
    assert store.pending_article_assets() == {other: {doc}}
    assert store.asset_paths_for_article(canonical, URL) == {}
    assert {s.article.url: set(s.asset_paths) for s in store.sync_article_snapshot_page()} == {
        canonical: set(),
        other: {doc},
    }
    with store.database.session_factory.begin() as session:
        session.delete(session.get(Article, other))
    assert store.pending_article_assets() == {}


def test_pending_download_is_retryable_and_never_recreates_a_committed_event(
    make_store, make_source_config
):
    store = make_store()
    source = make_source_config(seed_urls=[])
    article = extract_page(URL, _html(), "text/html", "news").article
    store.save_article_and_enqueue_for_sync(article, document_urls=set(DOCUMENTS))
    first, second = DOCUMENTS
    _save(store, first, access_mode="login_required")
    _save(store, second, error="download failed")
    assert store.pending_article_assets() == {}
    path = _save(store, second)
    path.unlink()
    assert _resume(store, source)["errors"] == 1
    assert store.pending_article_assets() == {URL: {second}}
    path.write_bytes(b"corrupt")
    assert _resume(store, source)["errors"] == 1
    path.write_bytes(DOCUMENTS[second])
    with patch.object(Store, "finish_article_assets", side_effect=OSError("interrupted")):
        assert _resume(store, source)["errors"] == 1
    assert store.pending_article_assets() == {URL: {second}}
    assert _resume(store, source)["errors"] == 0
    assert store.pending_article_assets() == {}
    with store.database.session_factory() as session:
        assert len(session.scalars(select(SyncOutbox)).all()) == 2
    item = _batch(store, "recovered").items[0]
    assert [o.source_url for o in item.objects if o.kind == "asset"] == [second]


@pytest.mark.parametrize("state", ["acked", "batched", "pending", "corrupt-old-file"])
def test_office_suffix_refresh_reuses_only_a_verified_acknowledgment(
    make_store, make_source_config, state
):
    source = make_source_config(seed_urls=[])
    store = make_store(source)
    document = ROOT + "legacy.xlsx"
    mime = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    data = BytesIO()
    with ZipFile(data, "w") as package:
        package.writestr("[Content_Types].xml", "<Types/>")
        package.writestr("xl/workbook.xml", "<workbook/>")
    body = data.getvalue()
    # Model the archive before downloads recognized this legacy MIME alias.
    with patch("ustc_crawler.store.download_media_type", return_value="text/plain"):
        original = store.save_asset(url=document, source_url=URL, body=body, mime_type="text/plain")
    assert original.suffix == ".txt"
    article = extract_page(URL, _html(urls=[document]), "text/html", source.id).article
    store.save_article_and_enqueue_for_sync(article, document_urls={document})
    outbox = IngestionOutbox(store.database)
    if state != "pending":
        batch = _batch(store, "legacy-office")
        assert batch.items[0].objects[-1].content_type == mime
        if state != "batched":
            outbox.mark_batch("legacy-office", status="acked")

    def event_snapshot():
        with store.database.session_factory() as session:
            event = session.scalars(select(SyncOutbox)).one()
            return (
                event.event_id,
                event.status,
                event.batch_id,
                event.updated_at,
                event.source_json,
                event.payload_json,
                event.payload_sha256,
                event.object_manifest_json,
            )

    before = event_snapshot()
    corrected = store.save_asset(
        url=document, source_url=URL, body=body, mime_type=mime, refresh_publications=True
    )
    assert corrected.suffix == ".xlsx"
    assert store.pending_article_assets() == {URL: {document}}
    if state == "corrupt-old-file":
        original.write_bytes(b"x" * len(body))
    with patch("ustc_crawler.crawl.Fetcher.fetch") as fetch:
        result = _resume(store, source)
        fetch.assert_not_awaited()
    assert result["errors"] == int(state != "acked")
    assert result["attachment_updates"] == 0
    assert store.pending_article_assets() == ({} if state == "acked" else {URL: {document}})
    if state == "acked":
        assert _resume(store, source)["attachment_updates"] == 0
        # The ordinary article save can see the corrected path on a later visit.
        store.save_article_and_enqueue_for_sync(article, document_urls={document})
        assert _batch(store, "after-refresh") is None

        publication, manifests = spool_publication(
            article, store.data_dir, asset_paths={document: (corrected, mime)}
        )
        asset = next(item for item in manifests if item.kind == "asset")
        other_dir = store.data_dir / "other"
        other_dir.mkdir()
        unmanaged = other_dir / corrected.name
        unmanaged.write_bytes(body)
        wrong_key = corrected.with_name("0" * 64 + ".xlsx")
        for manifest in (
            asset.model_copy(update={"local_path": str(unmanaged)}),
            asset.model_copy(update={"local_path": str(wrong_key)}),
            asset.model_copy(update={"filename": "changed.xlsx"}),
        ):
            altered = tuple(manifest if item.kind == "asset" else item for item in manifests)
            changed = publication.model_copy(
                update={"objects": [wire_manifest(item) for item in altered]}
            )
            with store.database.session_factory.begin() as session:
                with pytest.raises(ValueError, match="immutable outbox event changed"):
                    outbox.enqueue_publication_in_session_with_status(
                        session,
                        changed,
                        source=store.source_descriptor(source.id),
                        local_objects=altered,
                        asset_archive=store.data_dir,
                    )
    assert event_snapshot() == before


def test_canonical_documents_reuse_public_campus_http_bytes_for_all_owners(make_store):
    store = make_store()
    legacy = "http://lib.ustc.edu.cn/download/guide.pdf?id=27&v=2"
    current = legacy.replace("http:", "https:")
    body = b"%PDF-archived"
    path = store.save_asset(url=legacy, source_url=ROOT, body=body, mime_type="application/pdf")
    owners = {URL, ROOT + "info/1001/23502.htm"}
    for url in owners:
        page = extract_page(url, _html(urls=[legacy]), "text/html", "news")
        links = article_document_urls(page.article, set(page.links))
        assert links == {current}
        store.save_article_and_enqueue_for_sync(page.article, document_urls=links)
    batch = _batch(store, "legacy")
    assert {item.canonical_url for item in batch.items} == owners
    for item in batch.items:
        assert [(o.source_url, o.sha256) for o in item.objects if o.kind == "asset"] == [
            (current, hashlib.sha256(body).hexdigest())
        ]
    IngestionOutbox(store.database).mark_batch("legacy", status="acked")
    statements = []

    def count_queries(_conn, _cursor, statement, *_):
        if statement.lstrip().upper().startswith(("SELECT", "WITH")):
            statements.append(statement)

    event.listen(store.database.engine, "before_cursor_execute", count_queries)
    try:
        snapshots = store.sync_article_snapshot_page()
    finally:
        event.remove(store.database.engine, "before_cursor_execute", count_queries)
    assert len(statements) == 2
    assert {s.article.url for s in snapshots} == owners
    with closing(DashboardStore(store.db_path, store.data_dir)) as dashboard:
        for snapshot in snapshots:
            url = snapshot.article.url
            assert not snapshot.missing_assets
            assert snapshot.asset_paths == {current: (str(path), "application/pdf")}
            assert store.asset_paths_for_article(url) == snapshot.asset_paths
            files = dashboard.article_attachments(dashboard.article(url))
            assert set(files) == {current} and files[current].size == len(body)
            store.enqueue_article_for_sync(snapshot.article)
    assert _batch(store, "replay") is None
    updated = store.save_asset(
        url=current,
        source_url=URL,
        body=b"%PDF-updated",
        mime_type="application/pdf",
        refresh_publications=True,
    )
    assert store.pending_article_assets() == {url: {current} for url in owners}
    assert all(
        s.asset_paths[current][0] == str(updated) for s in store.sync_article_snapshot_page()
    )
    assert _batch(store, "legacy") == batch


@pytest.mark.parametrize(
    ("legacy", "current", "old_options", "new_options"),
    [
        ("example.test/a.pdf", "example.test/a.pdf", {}, None),
        ("ustc.edu.cn.example.test/a.pdf", "ustc.edu.cn.example.test/a.pdf", {}, None),
        ("ustc.edu.cn:8080/a.pdf", "ustc.edu.cn:8080/a.pdf", {}, None),
        ("ustc.edu.cn/a.pdf?id=1", "ustc.edu.cn/a.pdf?id=2", {}, None),
        ("ustc.edu.cn/a.pdf", "ustc.edu.cn/a.pdf", {"access_mode": "login_required"}, None),
        ("ustc.edu.cn/a.pdf", "ustc.edu.cn/a.pdf", {}, {"access_mode": "login_required"}),
        ("ustc.edu.cn/a.pdf", "ustc.edu.cn/a.pdf", {}, {"error": "removed"}),
    ],
)
def test_http_alias_cannot_override_a_current_row_or_cross_url_boundaries(
    make_store, legacy, current, old_options, new_options
):
    store = make_store()
    doc = "https://" + current
    for url, options in (("http://" + legacy, old_options), (doc, new_options)):
        if options is not None:
            store.save_asset(
                url=url, source_url=URL, body=b"%PDF-file", mime_type="application/pdf", **options
            )
    article = extract_page(URL, _html(urls=[doc]), "text/html", "news").article
    store.save_article_and_enqueue_for_sync(article, document_urls={doc})
    assert not any(o.kind == "asset" for o in _batch(store, "excluded").items[0].objects)
    assert not store.asset_paths_for_article(URL)
    assert not store.sync_article_snapshot_page()[0].asset_paths
    with closing(DashboardStore(store.db_path, store.data_dir)) as dashboard:
        assert not dashboard.article_attachments(dashboard.article(URL))


def test_download_respects_source_policy_at_refresh_time(make_store, make_source_config):
    store = make_store()
    article = extract_page(URL, _html(), "text/html", "news").article
    store.save_article_and_enqueue_for_sync(article, document_urls=set(DOCUMENTS))
    _batch(store, "original")
    IngestionOutbox(store.database).mark_batch("original", status="acked")
    _save(store, next(iter(DOCUMENTS)))
    assert _resume(store, make_source_config(seed_urls=[], discovery_only=True))["errors"] == 0
    assert not store.pending_article_assets()
    assert _batch(store, "excluded") is None


def test_failed_event_insert_rolls_back_article_and_links_together(make_store):
    store = make_store()
    article = extract_page(URL, _html(), "text/html", "news").article
    with patch.object(
        IngestionOutbox,
        "enqueue_publication_in_session_with_status",
        side_effect=ValueError("invalid"),
    ):
        with pytest.raises(ValueError, match="invalid"):
            store.save_article_and_enqueue_for_sync(article, document_urls=set(DOCUMENTS))
    assert not store.article_exists(URL)
    _save(store, next(iter(DOCUMENTS)))
    assert not store.pending_article_assets()


def test_scripted_viewer_and_template_appendix_are_article_documents():
    pdf, appendix = DOCUMENTS
    video = ROOT + "recording.mp4"
    unrelated = ROOT + "footer.doc"
    html = _html(urls=[]).replace(
        "</article>",
        f"""<div class="v_news_content">
        <script>var vsb_pdf_image_data=['/preview.jpg'];showVsbpdfIframe('{pdf}', '100%');</script>
        <script vurl="{video}"></script></div></article>
        <a class="appendix" href="{appendix}">申请表</a>
        <footer><a href="{unrelated}">其他下载</a></footer>""",
    )
    page = extract_page(URL, html, "text/html", "news")
    assert article_document_urls(page.article, set(page.links), page_html=html) == {
        pdf,
        video,
        appendix,
    }


def test_template_documents_outside_extracted_text_exclude_navigation():
    guide, other = DOCUMENTS
    article = extract_page(URL, _html(urls=[]), "text/html", "news").article
    original = f"""<div class="wp_articlecontent">
        <div class="card-footer"><a href="{guide}">附件</a></div>
        <aside><a href="{other}">热门下载</a></aside></div>"""
    assert article_document_urls(article, set(DOCUMENTS), page_html=original) == {guide}


@pytest.mark.parametrize("marker", ['class="wp_articlecontent"', 'id="wp_articlecontent"'])
def test_article_card_footer_keeps_named_forms_in_the_publication(make_store, marker):
    store = make_store()
    guide, schedule = DOCUMENTS
    unrelated = ROOT + "other.pdf"
    html = (
        _html(urls=[])
        .replace("</h1>", f"</h1><div {marker}>")
        .replace(
            "</article>",
            f"""<div class="card-footer text-muted"><ul>
        <li><a href="/schedule.pdf">参观日程.pdf</a></li>
        <li><a href="/guide.pdf">报名指南.pdf</a></li>
        </ul></div>
        <aside><div class="card-footer"><a href="{unrelated}">热门下载</a></div></aside>
        <div class="card-footer"><a href="/index.htm">网站导航</a></div>
        <footer><a href="{unrelated}">站点下载</a></footer></div></article>""",
        )
    )
    page = extract_page(URL, html, "text/html", "news")
    assert page.article
    assert [link for link in page.links if link in DOCUMENTS] == [schedule, guide]
    markdown = page.article.body_markdown
    assert markdown.index(f"[参观日程.pdf]({schedule})") < markdown.index(
        f"[报名指南.pdf]({guide})"
    )
    assert all(label not in markdown for label in ("网站导航", "热门下载", "站点下载"))
    links = article_document_urls(page.article, set(page.links), page_html=html)
    assert links == set(DOCUMENTS)
    for url in DOCUMENTS:
        _save(store, url)
    store.save_page(page, "news", 1)
    previous = extract_page(URL, _html(urls=[]), "text/html", "news")
    store.save_article_and_enqueue_for_sync(previous.article, document_urls=set())
    assert store.reindex_extractions(page_urls={URL})["enqueued"] == 1
    assert set(store.asset_paths_for_article(URL)) == links
    assert store.reindex_extractions(page_urls={URL})["enqueued"] == 0
    item = _batch(store, "forms").items[0]
    assert {o.source_url for o in item.objects if o.kind == "asset"} == set(DOCUMENTS)


def test_card_footers_outside_the_article_do_not_enter_the_body():
    guide, other = DOCUMENTS
    html = _html(urls=[]).replace(
        "</article>",
        f"""<div class="card-footer"><a href="{guide}">友情链接</a></div>
        <div class="recent-posts"><div class="card-footer">
        <a href="{other}">推荐阅读</a></div></div></article>""",
    )
    page = extract_page(URL, html, "text/html", "news")
    assert page.article
    assert not article_document_urls(page.article, set(page.links), page_html=html)
    assert "友情链接" not in page.article.body_text
    assert "推荐阅读" not in page.article.body_text


def test_recrawl_with_missing_archive_preserves_pending_refresh(make_store):
    store = make_store()
    article = extract_page(URL, _html(), "text/html", "news").article
    store.save_article_and_enqueue_for_sync(article, document_urls=set(DOCUMENTS))
    guide = next(iter(DOCUMENTS))
    _save(store, guide).unlink()
    with pytest.raises(FileNotFoundError, match="attachment missing"):
        store.save_article_and_enqueue_for_sync(article, document_urls=set(DOCUMENTS))
    assert store.pending_article_assets() == {URL: {guide}}


@pytest.mark.parametrize(
    "payload",
    [
        b"\xef\xbb\xbf \n<HTML><HEAD><TITLE>403 Forbidden</TITLE>",
        b'<style type="text/css">#kohana_error {}</style><div id="kohana_error">error</div>',
        b"<html><form action='/login'><input type='password'></form></html>",
    ],
)
def test_error_pages_never_become_public_documents(make_store, tmp_path, payload):
    store = make_store()
    url = ROOT + "broken.doc"
    assert (
        store.save_asset(url=url, source_url=URL, body=payload, mime_type="application/msword")
        is None
    )
    assert store.asset_paths_for_article(URL) == {}
    # Already archived before this check existed. Preserve the file for audit.
    article = extract_page(URL, _html(), "text/html", "news").article
    path = store.data_dir / "assets" / "legacy.doc"
    path.write_bytes(payload)
    with closing(DashboardStore(store.db_path, store.data_dir)) as dashboard:
        assert dashboard.local_path("assets/legacy.doc", "assets") is None
    good = tmp_path / "guide.pdf"
    good.write_bytes(b"%PDF-<html><title>403 Forbidden</title></html>")
    assets = {url: path, ROOT + "guide.pdf": good}
    objects = spool_article_objects(article, tmp_path, asset_paths=assets)
    assert [o.source_url for o in objects if o.kind == "asset"] == [ROOT + "guide.pdf"]
    assert path.read_bytes() == payload


@pytest.mark.parametrize(
    "payload",
    [
        b"<html><head><title>Quarterly Report</title></head><body>403 Forbidden</body>",
        b"Troubleshooting: <html><title>403 Forbidden</title>",
        b"PK\x03\x04<html><title>403 Forbidden</title>",
        b"<html><h1>2026 schedules</h1></html>",
        b"<html><h1>500 students enrolled</h1></html>",
    ],
)
def test_html_office_exports_text_and_binary_downloads_are_kept(make_store, payload):
    store = make_store()
    path = store.save_asset(
        url=ROOT + "report.doc", source_url=URL, body=payload, mime_type="application/msword"
    )
    assert path.read_bytes() == payload
