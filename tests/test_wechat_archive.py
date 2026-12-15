from __future__ import annotations

import base64
import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import pytest

from ustc_crawler.cli import main
from ustc_crawler.store import Store
from ustc_crawler.wechat.archive import (
    accounts_in,
    inventory,
    open_archive,
    register,
    row_post,
    save_post,
)
from ustc_crawler.wechat.catalog import read_catalog
from ustc_crawler.wechat.feeds import parse_feed
from ustc_crawler.wechat.files import rss_bytes
from ustc_crawler.wechat.publish import descriptor, document, enqueue
from ustc_crawler.wechat.records import (
    Account,
    Post,
    article_url,
    clean_body,
    date_string,
    from_biz,
    image_url,
    item_id,
    timestamp,
)
from ustc_crawler.wechat.sources import import_archive

ACCOUNT = Account("MP_WXS_1234567890", "测试协会", ("example-group",))
OTHER = Account("MP_WXS_9999999999", "测试学院")
BIZ = base64.b64encode(b"1234567890").decode()
SHORT = "https://mp.weixin.qq.com/s/example123"
LONG = f"https://mp.weixin.qq.com/s?__biz={BIZ}&mid=10&idx=2&sn={'1' * 32}"
COVER = "https://mmbiz.qpic.cn/mmbiz_png/abc/0?wx_fmt=png"
SENT = 1_700_000_000


@pytest.fixture
def archive(tmp_path):
    with open_archive(tmp_path / "wechat.sqlite") as db:
        register(db, [ACCOUNT, OTHER])
        yield db


def sqlite_source(path: Path, records: list[tuple]):
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS source_accounts(csv_fakeid TEXT PRIMARY KEY,name TEXT);
        CREATE TABLE IF NOT EXISTS articles(fakeid TEXT, article_key TEXT PRIMARY KEY,
            last_seen_at INTEGER,title TEXT,link TEXT,digest TEXT,cover TEXT,author_name TEXT,
            update_time INTEGER,create_time INTEGER,sent_time INTEGER,raw_json TEXT);
        """)
        db.execute("INSERT OR IGNORE INTO source_accounts VALUES (?,?)", (BIZ, ACCOUNT.name))
        for key, stamp, title, url, flags in records:
            db.execute(
                "INSERT OR REPLACE INTO articles VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    BIZ,
                    str(key),
                    stamp,
                    title,
                    url,
                    "<a>摘要</a>",
                    COVER,
                    "撰稿人",
                    SENT + 10,
                    SENT - 100,
                    SENT,
                    json.dumps(
                        {"article": {"aid": f"{key}_1", **flags}, "unpublished": "DO_NOT_EXPORT"}
                    ),
                ),
            )


def test_archived_text_post_recovers_lines_and_links_without_using_the_card(archive, tmp_path):
    source = tmp_path / "history.sqlite"
    item = {"item_show_type": 10}
    sqlite_source(source, [(1, 1, "活动通知", SHORT, item)])
    with closing(Store(tmp_path / "crawler.sqlite", tmp_path)) as store:
        import_archive(archive, source, [], mode="backfill")
        assert enqueue(archive, store, [ACCOUNT])[0]["publications"] == 1
        assert not archive.execute("SELECT body FROM posts").fetchone()[0]

        item["content"] = (
            "活动通知\r\n第一行 &amp; 第二行\n\n"
            f'<a href="{SHORT}b?key=discard" onclick="discard">阅读详情</a>'
            "<script>discard</script>"
        )
        sqlite_source(source, [(1, 1, "活动通知", SHORT, item)])
        result = import_archive(archive, source, [], mode="backfill", restart=True)[0]
        assert result["updated"] == 1
        post = row_post(archive.execute("SELECT * FROM posts").fetchone())
        assert post.url == SHORT and post.published == SENT and post.summary == "摘要"
        assert post.body == (
            f'<div>活动通知<br/>第一行 &amp; 第二行<br/><br/><a href="{SHORT}b">阅读详情</a></div>'
        )
        assert parse_feed(rss_bytes(archive, ACCOUNT, SHORT, 10, 0), ACCOUNT)[0].body == post.body
        doc = document(ACCOUNT, post)
        assert doc.extraction_method == "wechat-article"
        assert "第一行 & 第二行" in doc.body_text and "阅读详情" in doc.body_markdown
        assert "discard" not in doc.body_html + doc.body_markdown
        assert enqueue(archive, store, [ACCOUNT])[0]["publications"] == 1
        assert import_archive(archive, source, [], mode="incremental")[0]["unchanged"] == 1
        assert "publications" not in enqueue(archive, store, [ACCOUNT])[0]


def test_archived_title_removes_han_formatting_marks(archive, tmp_path):
    source = tmp_path / "history.sqlite"
    sqlite_source(source, [(1, 1, "\u200b科\u200b大\u202e华芳\u202c社\u200b", SHORT, {})])
    assert import_archive(archive, source, [], mode="backfill")[0]["inserted"] == 1
    assert archive.execute("SELECT title FROM posts").fetchone()[0] == "科大芳华社"


def test_archived_text_post_titles_only_shorten_a_duplicate_card(archive, tmp_path):
    source = tmp_path / "history.sqlite"
    first_line = "【协会活动通知】"
    opening = "欢迎大家周四参加本次线下讨论。"
    continuation = "这是留在正文里的活动信息。" * 6 + "\nhttps://example.org/details"
    rows = [
        (first_line + "\n" + continuation, first_line),
        (opening + continuation, opening),
        ("这是一段没有句号的长文" * 10, "这是一段没有句号的长文" * 10),
        (opening + continuation, "活动安排"),
        (opening + continuation, "社团联合活动具体日程安排" * 10),
    ]
    records = []
    for index, (body, title) in enumerate(rows, 1):
        if index <= 3:
            title = " ".join(body.splitlines())
        records.append(
            (index, index, title, SHORT + str(index), {"item_show_type": 10, "content": body})
        )
    sqlite_source(source, records)
    assert import_archive(archive, source, [], mode="backfill")[0]["inserted"] == 5
    posts = [row_post(row) for row in archive.execute("SELECT * FROM posts ORDER BY aid")]
    assert [post.title for post in posts] == [
        first_line,
        opening,
        rows[2][0][:59] + "…",
        rows[3][1],
        rows[4][1],
    ]
    assert [post.body for post in posts] == [
        "<div>" + body.replace("\n", "<br/>") + "</div>" for body, _ in rows
    ]


@pytest.mark.parametrize(
    "flags",
    [
        {"is_deleted": True},
        {"is_pay_subscribe": 1},
        {"ban_flag": 1},
        {"checking": 1},
        {"item_show_type": 0},
        {"content": "获取全文失败，请重试"},
        {"content": '<div class="paywall">受限</div>'},
        {"content": "https://example.org/"},
        {"content": {"text": "未知格式"}},
        {"content": None},
    ],
)
def test_text_posts_require_explicit_public_content(archive, tmp_path, flags):
    source = tmp_path / "history.sqlite"
    item = {"item_show_type": 10, "content": "正文", **flags}
    sqlite_source(source, [(1, 1, "同名消息", SHORT, item)])
    import_archive(archive, source, [], mode="incremental")
    assert not archive.execute("SELECT body FROM posts").fetchone()[0]


def test_album_upgrade_preserves_checkpoints_and_only_enqueues_changes(tmp_path):
    source = tmp_path / "history.sqlite"
    path = tmp_path / "wechat.sqlite"
    sqlite_source(source, [(1, 1, "讲座", SHORT, {}), (2, 2, "通知", SHORT + "b", {})])
    with closing(Store(tmp_path / "crawler.sqlite", tmp_path)) as store:
        with open_archive(path) as db:
            import_archive(db, source, [], mode="backfill")
            assert enqueue(db, store, [ACCOUNT])[0]["publications"] == 2
            db.executescript("""
                ALTER TABLE posts DROP COLUMN albums;
                ALTER TABLE queued DROP COLUMN supersedes;
                PRAGMA user_version = 1;
            """)
        with open_archive(path, read_only=True) as db:
            assert db.execute("PRAGMA user_version").fetchone()[0] == 1
            rss = rss_bytes(db, ACCOUNT, SHORT, 10, 0)
            assert [p.albums for p in parse_feed(rss, ACCOUNT)] == [(), ()]
            cursors = db.execute("SELECT * FROM progress ORDER BY mode").fetchall()
            markers = db.execute("SELECT * FROM queued ORDER BY url").fetchall()

        albums = [
            {"title": " 科普讲座 ", "album_id": "PRIVATE_ID"},
            {"title": "科普讲座"},
            {"title": "A &amp; B"},
            {"title": "缩略信息 ?ticket=discard"},
            {"title": "https://example.org/"},
            {"missing": "no title"},
        ]
        sqlite_source(source, [(1, 1, "讲座", SHORT, {"appmsg_album_infos": albums})])
        with open_archive(path) as db:
            assert db.execute("PRAGMA user_version").fetchone()[0] == 2
            assert db.execute("SELECT * FROM progress ORDER BY mode").fetchall() == cursors
            assert (
                db.execute(
                    "SELECT destination,url,seq,event_id FROM queued ORDER BY url"
                ).fetchall()
                == markers
            )
            assert "publications" not in enqueue(db, store, [ACCOUNT])[0]
            scan = import_archive(db, source, [], mode="backfill", restart=True)[0]
            assert scan["updated"] == scan["unchanged"] == 1
            assert enqueue(db, store, [ACCOUNT])[0]["publications"] == 1
            assert (
                import_archive(db, source, [], mode="backfill", restart=True)[0]["unchanged"] == 2
            )
            assert "publications" not in enqueue(db, store, [ACCOUNT])[0]
            rss = rss_bytes(db, ACCOUNT, SHORT, 10, 0)
            assert b"PRIVATE_ID" not in rss and b"discard" not in rss
            assert rss.count(b"<category ") == 2
            posts = {p.url: p for p in parse_feed(rss, ACCOUNT)}
            assert posts[SHORT].albums == ("科普讲座", "A & B")
            assert document(ACCOUNT, posts[SHORT]).category == "科普讲座 · A & B"
            assert document(ACCOUNT, posts[SHORT + "b"]).category == "微信公众号"


def test_publisher_can_change_or_remove_an_album_without_exposing_withdrawn_titles(archive):
    post = Post(ACCOUNT.mp_id, SHORT, "原文", SENT, SENT, albums=("原栏目",))
    with archive:
        save_post(archive, post, "wechatmp", observed=10)
        assert save_post(archive, replace(post, albums=()), "wewe-rss") == "unchanged"
        assert (
            save_post(archive, replace(post, albums=("新栏目",)), "wechatmp", observed=11)
            == "updated"
        )
        assert save_post(archive, post, "wechatmp", observed=10) == "unchanged"
        record = row_post(archive.execute("SELECT * FROM posts").fetchone())
        assert record.albums == ("新栏目",)
        assert save_post(archive, replace(record, albums=()), "wechatmp", observed=12) == "updated"
        assert row_post(archive.execute("SELECT * FROM posts").fetchone()).albums == ()
        for state in ("restricted", "deleted"):
            assert not replace(record, state=state).albums


def test_catalog_identity_alias_and_links(tmp_path, archive):
    path = tmp_path / "list.csv"
    path.write_text(
        f"id,公众号名称,faker_id,aliases\n{ACCOUNT.mp_id},新名称,{BIZ},example-group|学生社团\n",
        encoding="utf-8-sig",
    )
    register(archive, read_catalog(path), curated=True)
    row = accounts_in(archive, ["EXAMPLE-GROUP", ACCOUNT.name, "学生社团"])[0]
    assert row.name == "新名称" and row.source_id == "wechat-1234567890"
    assert descriptor(row).organization_level == "wechat"
    assert from_biz(BIZ.rstrip("=")) == ACCOUNT.mp_id
    register(archive, [replace(OTHER, aliases=("example-group",))])
    with pytest.raises(ValueError, match="ambiguous"):
        accounts_in(archive, ["example-group"])
    with pytest.raises(ValueError):
        from_biz("bad@@")
    path.write_text(f"id,name,faker_id\n{OTHER.mp_id},某学院,{BIZ}\n")
    with pytest.raises(ValueError):
        read_catalog(path)
    assert article_url(SHORT + "?scene=1&key=test#read", ACCOUNT.mp_id) == SHORT
    long = article_url(LONG + "&pass_ticket=discard&scene=99", ACCOUNT.mp_id)
    assert "pass_ticket" not in long and "scene" not in long and item_id(long) == "10_2"
    legacy = (
        f"http://mp.weixin.qq.com/mp/appmsg/show?__biz={BIZ}&appmsgid=20&itemidx=3&sign={'c' * 32}"
    )
    assert item_id(article_url(legacy, ACCOUNT.mp_id)) == "20_3"
    for link in (
        LONG + "&idx=3",
        LONG.replace("idx=2", "other=2"),
        SHORT.replace("com/", "com.example/"),
        "https://mp.weixin.qq.com/",
        SHORT + "?__biz=bogus",
    ):
        with pytest.raises(ValueError):
            article_url(link, ACCOUNT.mp_id)
    with pytest.raises(ValueError, match="another account"):
        article_url(LONG, OTHER.mp_id)
    assert image_url(COVER + "&ticket=discard") == COVER
    assert not image_url("https://qpic.cn.example.org/a")
    assert not image_url("https://user@qpic.cn/a")


def test_resumable_history_interleaved_arrivals_ties_and_corrections(archive, tmp_path):
    path = tmp_path / "history #100%.sqlite"
    sqlite_source(path, [(2, 1, "第一篇", SHORT, {}), (4, 3, "原题", SHORT + "b", {})])
    before = path.read_bytes()

    def run(mode="backfill", **options):
        return import_archive(archive, path, ["example-group"], mode=mode, **options)[0]

    result = run(limit=1)
    assert result["inserted"] == 1 and not result["complete"] and path.read_bytes() == before
    # Low key is behind the backfill cursor, while another new row moves its high bound.
    sqlite_source(path, [(1, 4, "后来补录", SHORT + "a", {}), (5, 5, "新文章", SHORT + "c", {})])
    assert run()["inserted"] == 2
    assert run()["scanned"] == 0
    assert run("incremental")["inserted"] == 1
    sqlite_source(path, [(0, 5, "同秒迟到", SHORT + "d", {}), (4, 6, "修改后", SHORT + "b", {})])
    assert not run("incremental", limit=1)["complete"]
    assert run("incremental")["updated"] == 1
    assert run("incremental")["unchanged"] == 1
    assert run(restart=True)["unchanged"] == 5
    row = archive.execute("SELECT * FROM posts WHERE url=?", (SHORT + "b",)).fetchone()
    assert (row["published"], row["updated"], row["title"], row["summary"]) == (
        SENT,
        SENT + 10,
        "修改后",
        "摘要",
    )
    assert row["aid"] == "4_1"
    assert "DO_NOT_EXPORT" not in str(dict(row))
    assert inventory(archive, [ACCOUNT])[0]["available"] == 5
    sqlite_source(path, [(4, 2, "旧快照", SHORT + "b", {})])
    assert run(restart=True)["unchanged"] == 5
    assert archive.execute("SELECT title FROM posts WHERE aid='4_1'").fetchone()[0] == "修改后"


def test_batch_failure_rolls_back_last_page_and_keeps_last_checkpoint(archive, tmp_path):
    path = tmp_path / "archive.sqlite"
    records = [(1000 + i, i, "标题", SHORT + str(i), {}) for i in range(202)]
    records[-1] = (1201, 201, "坏链接", "https://example.org/wrong", {})
    sqlite_source(path, records)
    result = import_archive(archive, path, [], mode="backfill")[0]
    assert result["error"] == "invalid_input" and result["scanned"] == 200
    assert archive.execute("SELECT count(*) FROM posts").fetchone()[0] == 200
    sqlite_source(path, [(1201, 201, "修复", SHORT + "x", {})])
    result = import_archive(archive, path, [], mode="backfill")[0]
    assert result["complete"] and result["inserted"] == 2
    assert not archive.execute("SELECT count(*) FROM progress WHERE error!=''").fetchone()[0]


@pytest.mark.parametrize("provider", ["wewe-rss", "we-mp-rss"])
def test_rss_sqlite_layouts_and_collection_dates(archive, tmp_path, provider):
    path = tmp_path / "source.sqlite"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE feeds(id TEXT,mp_name TEXT)")
        db.execute("INSERT INTO feeds VALUES (?,?)", (ACCOUNT.mp_id, ACCOUNT.name))
        db.execute(
            "CREATE TABLE articles(id TEXT,mp_id TEXT,title TEXT,pic_url TEXT,publish_time INTEGER,updated_at,created_at)"
        )
        db.executemany(
            "INSERT INTO articles VALUES (?,?,?,?,?,?,?)",
            [
                (f"example{n}", ACCOUNT.mp_id, "文章", COVER, SENT + n, stamp, None)
                for n, stamp in enumerate(
                    (None, SENT + 2, (SENT + 3) * 1000, "2024-01-01 00:00:00.200")
                )
            ],
        )
        if provider == "we-mp-rss":
            for col in (
                "url TEXT",
                "content_html TEXT",
                "description TEXT",
                "status INTEGER",
                "updated_at_millis INTEGER",
            ):
                db.execute(f"ALTER TABLE articles ADD COLUMN {col}")
            db.execute(
                "UPDATE articles SET url='https://mp.weixin.qq.com/s/'||id,content_html='<p>正文</p>',description='说明',status=4"
            )
            db.execute("UPDATE articles SET status=1000 WHERE id='example1'")
            db.execute("UPDATE articles SET status=0 WHERE id='example2'")
    assert import_archive(archive, path, [], mode="backfill")[0]["inserted"] == 4
    assert import_archive(archive, path, [], mode="incremental")[0]["unchanged"] == 1
    counts = inventory(archive, [ACCOUNT])[0]
    assert counts["available"] == (4 if provider == "wewe-rss" else 2)
    assert counts["bodies"] == (0 if provider == "wewe-rss" else 2)
    row = archive.execute("select * from posts where url like '%example3'").fetchone()
    assert row["published"] == row["updated"] == SENT + 3
    if provider == "we-mp-rss":
        assert counts["deleted"] == counts["restricted"] == 1
        assert (
            archive.execute(
                "select count(*) from posts where state!='available' and (body!='' or cover!='' or title!='')"
            ).fetchone()[0]
            == 0
        )


def test_short_and_long_links_merge_without_collapsing_multi_article_posts(archive):
    original = Post(ACCOUNT.mp_id, SHORT, "原题", SENT, SENT + 10, cover=COVER, aid="10_2")
    reprint = Post(
        ACCOUNT.mp_id,
        LONG,
        "旧标题",
        0,
        0,
        body="<p>正文</p>",
        campus_url="https://example.ustc.edu.cn/123.htm",
    )
    with archive:
        assert save_post(archive, original, "wechatmp") == "inserted"
        assert save_post(archive, reprint, "campus") == "updated"
        assert (
            save_post(
                archive, replace(reprint, url=LONG.replace("idx=2", "idx=3"), aid=""), "campus"
            )
            == "inserted"
        )
        assert save_post(archive, original, "wechatmp") == "unchanged"
        assert (
            save_post(archive, replace(original, title="过时", updated=SENT), "wechatmp")
            == "unchanged"
        )
    row = archive.execute("select * from posts where url=?", (SHORT,)).fetchone()
    assert row["title"] == "原题" and row["body"] == reprint.body and row["cover"] == COVER
    assert inventory(archive, [ACCOUNT])[0]["available"] == 2
    with pytest.raises(ValueError, match="owner"):
        save_post(archive, replace(original, mp_id=OTHER.mp_id), "wechatmp")
    with pytest.raises(ValueError, match="identity"):
        save_post(archive, replace(original, aid="10_9"), "wechatmp")
    with pytest.raises(ValueError):
        replace(reprint, aid="10_1")
    with pytest.raises(ValueError):
        replace(reprint, campus_url="http://outside.example/1.htm")


def test_body_is_static_and_metadata_not_a_body():
    raw = f"""<head><title>ignored</title></head><div id="js_content">
    <script>hidden</script><!--hidden--><div hidden>hidden</div>
    <a href="https://unrelated.example/?key=discard">文</a>
    <img src="https://example.org/fallback" data-src="{COVER}&amp;key=discard" onload="hidden">
    <iframe src="hidden"></iframe><img src="http://localhost/pixel"><b style="display:none">hidden</b>
    <p>正文</p></div>"""
    body = clean_body(raw, ACCOUNT.mp_id)
    assert "正文" in body and COVER in body
    for forbidden in ("hidden", "example.org", "discard", "localhost", "onload"):
        assert forbidden not in body
    for placeholder in (
        "请完成验证",
        "获取全文失败",
        "DELETED",
        "未知错误，请稍后再试",
        "你暂无权限查看此页面内容",
        "<div>微信扫一扫可打开此内容</div><p>使用完整服务</p>",
        '<div class="paywall">非公开</div>',
        "https://example.org/?ticket=discard",
    ):
        assert not clean_body(placeholder, ACCOUNT.mp_id)
    metadata = Post(ACCOUNT.mp_id, SHORT, "原题", SENT, SENT, summary="原题", cover=COVER)
    result = document(ACCOUNT, metadata)
    assert not result.body_html and not result.body_markdown and not result.summary
    assert result.extraction_method == "wechat-metadata" and len(result.images) == 1
    result = document(ACCOUNT, replace(metadata, body=body))
    assert result.extraction_method == "wechat-article" and len(result.images) == 1
    assert timestamp("2023-11-15 06:13:20") == SENT and timestamp(SENT * 1000) == SENT
    assert date_string(SENT).endswith("+08:00")


@pytest.mark.parametrize("feed_first", [True, False])
@pytest.mark.parametrize("provider", ["we-mp-rss", "wewe-rss"])
def test_feed_can_supply_missing_body_without_moving_the_original_send_time(
    archive, feed_first, provider
):
    original = Post(ACCOUNT.mp_id, SHORT, "发文标题", SENT, SENT, albums=("栏目",))
    feed = Post(
        ACCOUNT.mp_id,
        SHORT,
        "订阅标题",
        SENT + 99,
        SENT + 99,
        body="<p>从订阅取得的正文</p>",
        summary="补充摘要",
    )
    inputs = [(original, "wechatmp"), (feed, provider)]
    if feed_first:
        inputs.reverse()
    with archive:
        for item, source in inputs:
            save_post(archive, item, source, observed=10)
        assert save_post(archive, feed, provider, observed=20) == "unchanged"
        post = row_post(archive.execute("SELECT * FROM posts").fetchone())
        assert post.published == post.updated == SENT
        assert post.title == original.title and post.albums == original.albums
        assert post.body == feed.body and post.summary == feed.summary


def test_outbox_handoff_restart_edits_and_withdrawals(archive, tmp_path):
    original = Post(ACCOUNT.mp_id, SHORT, "第一版", SENT, SENT, cover=COVER)
    other = replace(original, url=SHORT + "b", state="restricted")
    with archive:
        save_post(archive, original, "wechatmp")
        save_post(archive, other, "wechatmp")
    with closing(Store(tmp_path / "crawler.sqlite", tmp_path)) as store:

        def send(**kwargs):
            return enqueue(archive, store, [ACCOUNT], **kwargs)[0]

        assert send()["publications"] == 1
        assert "publications" not in send()
        with archive:
            archive.execute("DELETE FROM queued")
        assert send()["publications"] == 1
        assert send(replay=True)["publications"] == 1
        with archive:
            save_post(
                archive,
                replace(original, title="第二版", body="<p>内容</p>", updated=SENT + 3),
                "wechatmp",
            )
        assert send()["publications"] == 1
        with archive:
            save_post(archive, replace(original, state="deleted", updated=SENT + 5), "wechatmp")
            assert save_post(archive, original, "wechatmp") == "unchanged"
        assert send()["withdrawals"] == 1
        assert "withdrawals" not in send()
        with closing(sqlite3.connect(tmp_path / "crawler.sqlite")) as db:
            events = [
                (json.loads(p), json.loads(s))
                for p, s in db.execute("SELECT payload_json,source_json FROM sync_outbox")
            ]
        assert len(events) == 3
        assert all(
            source["organizationLevel"] == "wechat" and item["canonicalUrl"] == SHORT
            for item, source in events
        )
        assert sum(bool(item.get("tombstone")) for item, _ in events) == 1
        assert {obj["kind"] for item, _ in events for obj in item.get("objects", [])} == {
            "body_html",
            "body_markdown",
        }


def test_cli_file_import_and_read_only_reconciliation(tmp_path, archive, capsys):
    input_file = tmp_path / "articles.csv"
    input_file.write_text(f"id,title,url,published\n{ACCOUNT.mp_id},新文章,{SHORT},{SENT}\n")

    def run(verb, *args):
        code = main(
            ["wechat", verb, "--source", "example-group", "--data-dir", str(tmp_path), *args]
        )
        return code, json.loads(capsys.readouterr().out)[0]

    assert run("load", "--input", str(input_file))[1]["inserted"] == 1
    with closing(Store(tmp_path / "crawler.sqlite", tmp_path)):
        pass
    code, row = run("reconcile")
    assert code == 2 and row["missing"] == 1
    assert run("enqueue")[1]["publications"] == 1
    code, row = run("reconcile")
    assert code == 2 and row["pending"] == 1
    with closing(sqlite3.connect(tmp_path / "crawler.sqlite")) as db, db:
        db.execute("UPDATE sync_outbox SET status='acked'")
    code, row = run("reconcile")
    assert code == 0 and row["acked"] == row["expected"] == 1
    with archive:
        save_post(archive, Post(ACCOUNT.mp_id, SHORT, "标题更新", SENT, SENT + 1), "export")
    assert run("reconcile")[1]["missing"] == 1


def test_command_rejects_unknown_inputs_without_echoing_rows(tmp_path, capsys):
    assert (
        main(
            [
                "wechat",
                "import",
                "--mode",
                "backfill",
                "--input",
                str(tmp_path / "private.sqlite"),
                "--data-dir",
                str(tmp_path),
            ]
        )
        == 2
    )
    err = capsys.readouterr().err
    assert "private.sqlite" not in err and "failed" in err
    assert main(["wechat", "status", "--data-dir", str(tmp_path)]) == 0
    assert json.loads(capsys.readouterr().out) == []
