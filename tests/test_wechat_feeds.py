from __future__ import annotations

import asyncio
import threading
import xml.etree.ElementTree as ET
from contextlib import contextmanager

import httpx
import pytest

from ustc_crawler.wechat.archive import inventory, open_archive, register, row_post, save_post
from ustc_crawler.wechat.desk import Desk
from ustc_crawler.wechat.feeds import TIME_SOURCE, base_url, fetch_feeds, parse_feed
from ustc_crawler.wechat.files import import_file, read_file, rss_bytes
from ustc_crawler.wechat.publish import document
from ustc_crawler.wechat.records import Account, Post

ACCOUNT = Account("MP_WXS_1234567890", "示例协会", ("test-group",))
OTHER = Account("MP_WXS_9876543210", "学院")
ROOT = "https://feed.example.org/rss"
PERMALINK = "https://mp.weixin.qq.com/s/example1234"
CONTENT = "http://purl.org/rss/1.0/modules/content/"
DATE = "Tue, 14 Nov 2023 22:13:20 GMT"


@pytest.fixture
def db(tmp_path):
    with open_archive(tmp_path / "wechat.sqlite") as ledger:
        register(ledger, [ACCOUNT, OTHER])
        yield ledger


def feed(*ids, body="", channel=ACCOUNT.name):
    items = "".join(
        f"""<item><title>第 {num} 篇</title><link>{PERMALINK}{num}?scene=23</link>
    <description>摘要</description><pubDate>{DATE}</pubDate><dc:creator>编辑部</dc:creator>
    <enclosure url="https://mmbiz.qpic.cn/example/0" type="image/jpeg" length="0"/>
    <content:encoded><![CDATA[{body}]]></content:encoded></item>"""
        for num in ids
    )
    return f"""<rss version="2.0" xmlns:content="{CONTENT}" xmlns:dc="http://purl.org/dc/elements/1.1/">
    <channel><title>{channel}</title><link>{ROOT}</link>{items}</channel></rss>""".encode()


def run(db, handler, *, accounts=None, mode="backfill", provider="we-mp-rss", **kwargs):
    def mock(request):
        assert "cookie" not in request.headers and "authorization" not in request.headers
        if request.url.path == "/robots.txt":
            return httpx.Response(
                200, text="User-agent: *\nAllow: /", headers={"Set-Cookie": "ignore=1"}
            )
        return handler(request)

    return asyncio.run(
        fetch_feeds(
            db,
            accounts or [ACCOUNT],
            base=ROOT,
            provider=provider,
            mode=mode,
            page_size=2,
            transport=httpx.MockTransport(mock),
            delay=0,
            **kwargs,
        )
    )


@pytest.mark.parametrize(
    ("provider", "route", "key", "start", "second"),
    [("we-mp-rss", "feed", "offset", 0, 2), ("wewe-rss", "feeds", "page", 1, 2)],
)
def test_backfill_page_resume_overlap_capped_page_and_empty_end(
    db, provider, route, key, start, second
):
    calls = []

    def send(request):
        assert request.url.path == f"/rss/{route}/{ACCOUNT.mp_id}.rss"
        assert request.url.params["limit"] == "2"
        pos = int(request.url.params[key])
        calls.append(pos)
        data = {
            start: feed(5, 4),
            second: feed(4, 3),
            second + (2 if key == "offset" else 1): feed(2),
        }
        return httpx.Response(200, content=data.get(pos, feed()))

    first = run(db, send, provider=provider, max_pages=1)[0]
    assert not first["complete"] and first["inserted"] == 2
    second_result = run(db, send, provider=provider)[0]
    assert second_result["complete"] and second_result["inserted"] == 2
    assert calls == ([0, 2, 4, 5] if key == "offset" else [1, 2, 3, 4])
    assert run(db, send, provider=provider)[0]["complete"] and len(calls) == 4
    assert run(db, send, provider=provider, restart=True)[0]["unchanged"] == 5
    assert inventory(db, [ACCOUNT])[0]["available"] == 4


def test_we_mp_feed_uses_publisher_scoped_article_identity():
    def native_entry(entry_id):
        return feed(7, body="<p>原始内容</p>").replace(
            b"<item>", f"<item><id>{entry_id}</id>".encode()
        )

    assert parse_feed(native_entry("1234567890-13_2"), ACCOUNT)[0].aid == "13_2"
    assert not parse_feed(native_entry("unrelated-feed-id"), ACCOUNT)[0].aid
    with pytest.raises(ValueError, match="another account"):
        parse_feed(native_entry("9876543210-13_2"), ACCOUNT)


def test_incremental_resets_to_head_and_requires_two_overlap_pages(db):
    pages = [feed(8, 7), feed(6, 5), feed(4, 3), feed(2, 1)]
    calls = []

    def send(request):
        pos = int(request.url.params["offset"]) // 2
        calls.append(pos)
        return httpx.Response(200, content=pages[pos] if pos < len(pages) else feed())

    assert run(db, send)[0]["inserted"] == 8
    pages[:] = [feed(8, 7), feed(10, 9), feed(6, 5), feed(4, 3), feed(2, 1)]
    calls.clear()
    first = run(db, send, mode="incremental", max_pages=2)[0]
    assert first["inserted"] == 2 and not first["complete"]
    assert run(db, send, mode="incremental")[0]["complete"]
    assert calls == [0, 1, 2, 3]
    calls.clear()
    assert run(db, send, mode="incremental")[0]["complete"]
    assert calls == [0, 1]


def test_failed_repeated_malformed_and_wrong_owner_pages_never_advance(db):
    positions = []
    replies = iter(
        [
            httpx.Response(200, content=feed(2, 1)),
            httpx.Response(429),
            httpx.Response(200, content=feed(2, 1)),
            httpx.Response(200, content=b"<not RSS>"),
            httpx.Response(200, content=feed(3, channel=OTHER.name)),
            httpx.Response(200, content=feed(4, 3)),
            httpx.Response(200, content=feed()),
        ]
    )

    def send(request):
        positions.append(int(request.url.params["offset"]))
        return next(replies)

    failed = run(db, send, accounts=[ACCOUNT, OTHER])
    assert len(failed) == 1 and failed[0]["error"] == "http_429"
    for expected in ("repeated_page", "invalid_feed", "invalid_feed"):
        assert run(db, send)[0]["error"] == expected
        assert inventory(db, [ACCOUNT])[0]["available"] == 2
    assert run(db, send)[0]["inserted"] == 2
    assert positions == [0, 2, 2, 2, 2, 2, 4]
    assert not inventory(db, [ACCOUNT])[0]["scans"][0]["error"]


def test_respects_robots_and_redirects(db):
    def block(request):
        assert request.url.path == "/robots.txt"
        return httpx.Response(200, text="User-agent: *\nDisallow: /rss/")

    result = asyncio.run(
        fetch_feeds(
            db,
            [ACCOUNT],
            base=ROOT,
            mode="incremental",
            provider="we-mp-rss",
            transport=httpx.MockTransport(block),
            delay=0,
        )
    )
    assert result[0]["error"] == "robots_rule_disallowed"
    assert (
        run(db, lambda r: httpx.Response(302, headers={"location": "https://example.org/"}))[0][
            "error"
        ]
        == "http_302"
    )
    for value in (
        "http://feed.example.org",
        "https://user@example.org",
        "https://example.org?q=foo",
        "https://example.org/#fragment",
    ):
        with pytest.raises(ValueError):
            base_url(value)


def test_xml_and_file_import_round_trip_is_atomic(db):
    with pytest.raises(ValueError):
        parse_feed(b"<!DOCTYPE rss>" + feed(1), ACCOUNT)
    with pytest.raises(ValueError):
        parse_feed(b'<!DOCTYPE rss [<!ENTITY x "bad">]>' + feed(1), ACCOUNT)
    body = '<p>正文</p><img data-src="https://mmbiz.qpic.cn/a/0" onerror="discard">'
    assert import_file(db, ACCOUNT, feed(1, body=body), "rss")["inserted"] == 1
    html = f"""<html><meta property="og:url" content="{PERMALINK}2">
    <h1 id="activity-name">标题</h1><span id="js_name">test-group</span>
    <time id="publish_time">2023年11月15日 06:13</time><main id="js_content">{body}</main></html>""".encode()
    assert import_file(db, ACCOUNT, html, "html")["inserted"] == 1
    with pytest.raises(ValueError):
        import_file(db, OTHER, html, "html")
    with pytest.raises(ValueError):
        import_file(
            db, ACCOUNT, html.replace(b"<main", b'<div class="paywall"></div><main'), "html"
        )
    csv = f"id,title,url,published\n{ACCOUNT.mp_id},标题,{PERMALINK}3,1700000000\n"
    with pytest.raises(ValueError):
        import_file(
            db, ACCOUNT, (csv + f"{OTHER.mp_id},标题,{PERMALINK}4,1700000000\n").encode(), "csv"
        )
    assert inventory(db, [ACCOUNT])[0]["available"] == 2
    assert import_file(db, ACCOUNT, csv.encode(), "csv")["inserted"] == 1
    with db:
        save_post(
            db,
            Post(
                ACCOUNT.mp_id,
                PERMALINK + "5",
                "无发布时间",
                0,
                0,
                campus_url="https://test.ustc.edu.cn/1.htm",
            ),
            "campus",
        )
    xml = rss_bytes(db, ACCOUNT, "http://127.0.0.1/feed/" + ACCOUNT.mp_id + ".rss", 20, 0)
    assert b"onerror" not in xml and b"1970" not in xml
    articles = parse_feed(xml, ACCOUNT)
    assert len(articles) == 4 and articles[-1].published == 0
    assert sum(bool(x.body) for x in articles) == 2
    assert articles[0].cover and articles[0].author == "编辑部"
    with pytest.raises(ValueError):
        parse_feed(xml, OTHER)


def snapshot(*ids):
    xml = feed(*ids, channel="示例协会 | wechat-feeds", body="第 1 篇")
    return xml.replace(ROOT.encode(), b"http://MTIzNDU2Nzg5MA.favicon.privacyhide.com/favicon.ico")


def test_archived_rss_only_loads_explicit_files_as_metadata(db):
    xml = snapshot(1)
    with pytest.raises(ValueError, match="identity"):
        parse_feed(xml, ACCOUNT)
    assert read_file(xml, "rss", ACCOUNT) == [
        Post(ACCOUNT.mp_id, PERMALINK + "1", "第 1 篇", 1700000000, 1700000000)
    ]
    assert import_file(db, ACCOUNT, xml, "xml")["inserted"] == 1
    assert import_file(db, ACCOUNT, snapshot(2, 1), "xml") == {
        "source_id": ACCOUNT.source_id,
        "scanned": 2,
        "inserted": 1,
        "unchanged": 1,
    }
    assert import_file(db, ACCOUNT, snapshot(2, 1), "rss")["unchanged"] == 2
    assert {r["origin"] for r in db.execute("select origin from posts")} == {"wechat-feeds"}
    assert inventory(db, [ACCOUNT])[0]["bodies"] == 0


@pytest.mark.parametrize("provider", ["export", "we-mp-rss", "wewe-rss"])
def test_snapshot_time_evidence_survives_mixed_feed_round_trip(db, tmp_path, provider):
    import_file(db, ACCOUNT, snapshot(1), "xml")
    import_file(db, ACCOUNT, feed(2), "xml")
    xml = rss_bytes(db, ACCOUNT, ROOT, 10, 0)
    first, second = ET.fromstring(xml).findall("channel/item")
    assert first.findtext(TIME_SOURCE) == "wechat-feeds"
    assert second.find(TIME_SOURCE) is None
    post = parse_feed(xml, ACCOUNT)[0]
    assert document(ACCOUNT, post, snapshot_date=True).category == "微信公众号 · 日期取自历史订阅"
    assert document(ACCOUNT, post).category == "微信公众号"
    with open_archive(tmp_path / "other.sqlite") as target:
        register(target, [ACCOUNT])
        if provider == "export":
            import_file(target, ACCOUNT, xml, "rss")
        else:
            pages = iter([xml, feed()])
            result = run(
                target, lambda _: httpx.Response(200, content=next(pages)), provider=provider
            )
            assert result[0]["inserted"] == 2 and result[0]["complete"]
        assert [r[0] for r in target.execute("select origin from posts order by url")] == [
            "wechat-feeds",
            provider,
        ]
        original = Post(ACCOUNT.mp_id, post.url, "原始时间", 1699999900, 1699999900)
        with target:
            assert save_post(target, original, "wechatmp") == "updated"
        import_file(target, ACCOUNT, xml, "xml")
        assert (
            target.execute("select published from posts where url=?", (post.url,)).fetchone()[0]
            == original.published
        )
        updated = rss_bytes(target, ACCOUNT, ROOT, 10, 0)
        assert not ET.fromstring(updated).findall("channel/item/" + TIME_SOURCE)


def test_invalid_time_markers_reject_the_whole_file(db):
    root = ET.fromstring(feed(1, 2))
    entry = root.findall("channel/item")[1]
    invalid = ET.SubElement(entry, TIME_SOURCE)
    invalid.text = "wechatmp"
    for _ in range(2):
        with pytest.raises(ValueError, match="time source"):
            import_file(db, ACCOUNT, ET.tostring(root), "xml")
        invalid.text = "wechat-feeds"
        ET.SubElement(entry, TIME_SOURCE).text = "wechat-feeds"
    assert inventory(db, [ACCOUNT])[0]["records"] == 0


def test_archived_rss_validates_identity_and_whole_file_before_import(db):
    xml = snapshot(1, 2)
    with pytest.raises(ValueError):
        import_file(db, ACCOUNT, xml, "xml", filename="OTg3NjU0MzIxMA==.xml")
    for invalid in (
        xml.replace("示例协会".encode(), "学院".encode()),
        xml.replace("示例协会".encode(), ACCOUNT.mp_id.encode()),
        xml.replace(b"MTIzNDU2Nzg5MA.", b"OTg3NjU0MzIxMA."),
        xml.replace(b"MTIzNDU2Nzg5MA.", b"mtizndu2nzg5ma."),
        xml.replace(b"/favicon.ico", b"/favicon.ico?unexpected"),
        xml.replace(b" | wechat-feeds", b""),
        xml.replace(b"<channel>", b"<channel><link>extra</link>"),
        xml.replace(b"<item>", b"<item><title>extra</title>"),
        xml.replace(b"2?scene=23", b"2?__biz=OTg3NjU0MzIxMA=="),
        xml.replace(DATE.encode(), b""),
    ):
        with pytest.raises(ValueError):
            import_file(db, ACCOUNT, invalid, "xml")
    assert inventory(db, [ACCOUNT])[0]["records"] == 0


def test_early_snapshots_require_the_original_encoded_filename(db):
    name = "MTIzNDU2Nzg5MA==.xml"
    atom = f"""<feed xmlns="http://www.w3.org/2005/Atom">
        <title>示例协会 | wechat-feeds</title>
        <id>https://github.com/hellodword/wechat-feeds</id>
        <entry><title>第 1 篇</title><updated>2023-11-15T06:13:20+08:00</updated>
        <id>tag:mp.weixin.qq.com,2023-11-15:/s/example12341</id>
        <link href="{PERMALINK}1" rel="alternate"/><summary>摘要</summary></entry>
    </feed>""".encode()
    rss = snapshot(1).replace(
        b"http://MTIzNDU2Nzg5MA.favicon.privacyhide.com/favicon.ico",
        b"https://wechat.privacyhide.com/",
    )
    for xml in (atom, rss):
        with pytest.raises(ValueError):
            parse_feed(xml, ACCOUNT)
        with pytest.raises(ValueError):
            import_file(db, ACCOUNT, xml.replace(b" | wechat-feeds", b""), "xml", filename=name)
        for filename in ("", "archive.xml", "OTg3NjU0MzIxMA==.xml"):
            with pytest.raises(ValueError):
                import_file(db, ACCOUNT, xml, "xml", filename=filename)
    for invalid in (
        atom.replace(b"2023-11-15:/s/", b"2023-11-14:/s/"),
        atom.replace(b"alternate", b"via"),
        atom.replace(b"example12341</id>", b"example12342</id>"),
        atom.replace(b"hellodword/", b"other/"),
        atom.replace(b"<entry>", b"<entry><link/>"),
        b"<!DOCTYPE feed>" + atom,
    ):
        with pytest.raises(ValueError):
            import_file(db, ACCOUNT, invalid, "xml", filename=name)
    assert inventory(db, [ACCOUNT])[0]["records"] == 0
    assert import_file(db, ACCOUNT, atom, "xml", filename=name)["inserted"] == 1
    assert import_file(db, ACCOUNT, rss, "xml", filename=name)["unchanged"] == 1
    assert read_file(atom, "xml", ACCOUNT, filename=name) == read_file(
        rss, "xml", ACCOUNT, filename=name
    )


@pytest.mark.parametrize("snapshot_first", [True, False])
def test_snapshot_never_overrides_a_dated_original_or_withdrawal(db, snapshot_first):
    if snapshot_first:
        import_file(db, ACCOUNT, snapshot(1), "xml")
    original = Post(
        ACCOUNT.mp_id,
        PERMALINK + "1",
        "原文",
        1699999900,
        1699999900,
        body="<p>原文正文</p>",
        albums=("专辑",),
    )
    with db:
        save_post(db, original, "wechatmp")
        save_post(db, Post(ACCOUNT.mp_id, PERMALINK + "2", "", 0, 0, state="deleted"), "wechatmp")
    assert import_file(db, ACCOUNT, snapshot(2, 1), "xml")["unchanged"] == 2
    rows = list(db.execute("select * from posts order by url"))
    assert rows[0]["origin"] == "wechatmp" and rows[0]["published"] == original.published
    assert rows[0]["body"] == original.body and rows[0]["title"] == original.title
    assert rows[0]["albums"] == '["专辑"]'
    assert rows[1]["state"] == "deleted"


@contextmanager
def running_desk(path):
    with Desk(path, 0) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()
        try:
            with httpx.Client(
                base_url="http://" + server.host, timeout=3, trust_env=False
            ) as client:
                yield client
        finally:
            server.shutdown()
            thread.join(timeout=5)


def test_local_desk_loopback_import_and_both_readers(db, tmp_path):
    with db:
        save_post(
            db,
            Post(ACCOUNT.mp_id, PERMALINK, "已撤回", 1700000000, 1700000000, state="deleted"),
            "wechatmp",
        )
    with running_desk(tmp_path / "wechat.sqlite") as client:
        res = client.get("/")
        assert (
            res.status_code == 200
            and "frame-ancestors 'none'" in res.headers["content-security-policy"]
        )
        assert "ustclug" in res.text and client.get("/desk.js").status_code == 200
        assert client.get("/accounts", headers={"Host": "unrelated.example.org"}).status_code == 403
        endpoint = f"/import/{ACCOUNT.mp_id}/xml"
        headers = {"Content-Type": "application/octet-stream", "Origin": "https://example.org"}
        assert client.post(endpoint, content=feed(1), headers=headers).status_code == 403
        headers["Origin"] = str(client.base_url).rstrip("/")
        assert client.post(endpoint, content=b"broken", headers=headers).status_code == 400
        assert client.post(endpoint, content=feed(1, 2), headers=headers).json()["inserted"] == 2
        entries = client.get("/posts/" + ACCOUNT.mp_id).json()
        assert len(entries) == 2 and entries[1]["url"] == PERMALINK + "2"
        assert not entries[0]["snapshot_date"]
        assert client.post(endpoint, content=snapshot(3), headers=headers).json()["inserted"] == 1
        assert client.get("/posts/" + ACCOUNT.mp_id).json()[2]["snapshot_date"]
        for url in [
            f"/feed/{ACCOUNT.mp_id}.rss?offset=1&limit=1",
            f"/feeds/{ACCOUNT.mp_id}.rss?page=2&limit=1",
        ]:
            reply = client.get(url)
            assert reply.status_code == 200
            assert ET.fromstring(reply.content).findtext("./channel/item/link") == entries[1]["url"]
            assert "已撤回" not in reply.text
        assert client.get("/unknown").status_code == 404
        assert not (tmp_path / "crawler.sqlite").exists()


def test_csv_explicit_unknown_date_can_be_filled_without_losing_body(db):
    def load(date, title, body):
        data = (
            "id,title,url,published,updated,body\n"
            f"{ACCOUNT.mp_id},{title},{PERMALINK},{date},1800000000,{body}\n"
        )
        return import_file(db, ACCOUNT, data.encode(), "csv")

    with pytest.raises(ValueError):
        load("", "日期漏填", "")
    assert load("unknown", "归档标题", "归档正文")["inserted"] == 1
    post = row_post(db.execute("SELECT * FROM posts").fetchone())
    assert not document(ACCOUNT, post).published_at
    assert b"<pubDate>" not in rss_bytes(db, ACCOUNT, ROOT, 10, 0)
    dated = Post(ACCOUNT.mp_id, PERMALINK, "原始标题", 1700000000, 1700000000)
    assert save_post(db, dated, "wechatmp") == "updated"
    assert load("unknown", "过期标题", "过期正文")["unchanged"] == 1
    row = db.execute("SELECT * FROM posts").fetchone()
    assert row["published"] == 1700000000
    assert row["title"] == "原始标题"
    assert row["body"] == "归档正文"
