from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing

import pytest

from ustc_crawler.cli import main
from ustc_crawler.wechat.archive import inventory, open_archive, register, row_post, save_post
from ustc_crawler.wechat.campus import import_campus
from ustc_crawler.wechat.publish import document
from ustc_crawler.wechat.records import Account, Post, timestamp
from ustc_crawler.wechat.refresh import refresh
from ustc_crawler.wechat.sources import import_archive

ACCOUNT = Account("MP_WXS_1234567890", "示例社团", ("test-org",))
BIZ = "MTIzNDU2Nzg5MA=="
OTHER = "MP_WXS_9876543210"
SHORT = "https://mp.weixin.qq.com/s/example12"
LONG = f"https://mp.weixin.qq.com/s?__biz={BIZ}&mid=7&idx=2&sn={'a' * 32}"
HOST = "example.ustc.edu.cn"
SOURCE = "https://" + HOST + "/post"
TITLE = "第一次校园分享会"
DATE = "2024-01-03 20:30"


@pytest.fixture
def catalog(tmp_path):
    path = tmp_path / "catalog.csv"
    path.write_text(
        f"id,name,aliases,campus_hosts\n{ACCOUNT.mp_id},{ACCOUNT.name},test-org,{HOST}\n"
    )
    return path


@pytest.fixture
def archive(tmp_path):
    with open_archive(tmp_path / "wechat.sqlite") as db:
        register(db, [ACCOUNT])
        yield db


def page(
    path,
    url,
    body,
    *,
    verified=True,
    access="public",
    final=None,
    blocked=False,
    stamp="2024-01-04",
):
    digest = hashlib.sha256(body.encode()).hexdigest()
    folder = path.parent / "pages"
    folder.mkdir(exist_ok=True)
    (folder / (digest + ".html")).write_text(body if verified else "wrong bytes")
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS pages(
             url TEXT PRIMARY KEY,final_url TEXT, access_mode TEXT, blocked_by_robots INTEGER,
             status INTEGER, raw_path TEXT, fetched_at TEXT,sha256 TEXT)""")
        db.execute(
            "INSERT OR REPLACE INTO pages VALUES(?,?,?,?,?,?,?,?)",
            (url, final or url, access, int(blocked), 200, "ignored", stamp, digest),
        )


def test_campus_verified_ownership_ignores_plain_short_links_and_invalid_pages(
    archive, catalog, tmp_path
):
    source = tmp_path / "public.sqlite"
    link = f'<a href="{LONG}">{TITLE}</a>'
    page(source, SOURCE, link)
    page(source, SOURCE + "2", f'<a href="{SHORT}">{TITLE}</a>')
    page(source, SOURCE + "3", link.replace(BIZ, "OTg3NjU0MzIxMA=="))
    page(source, SOURCE + "4", link.replace("idx=2", "idx=4"), access="private")
    page(source, SOURCE + "5", link.replace("idx=2", "idx=5"), final="https://outside.example.org")
    page(source, SOURCE + "6", link.replace("idx=2", "idx=6"), blocked=True)
    page(
        source, SOURCE + "7", link.replace("idx=2", "idx=7").replace(TITLE, "附件1 报名申请表.docx")
    )
    page(source, SOURCE + "8?key=discard", link.replace("idx=2", "idx=8"))
    page(source, "https://not-example.ustc.edu.cn/", link.replace("idx=2", "idx=9"))

    def scan(mode="backfill", **kwargs):
        return import_campus(archive, source, catalog, [ACCOUNT], mode=mode, **kwargs)[0]

    assert not scan(limit=1)["complete"]
    assert scan()["complete"] and scan()["scanned"] == 0
    stats = inventory(archive, [ACCOUNT])[0]
    assert stats["available"] == 1 and not stats["bodies"] and not stats["earliest"]
    row = archive.execute("SELECT * FROM posts").fetchone()
    assert row["campus_url"] == SOURCE and row["aid"] == "7_2" and row["published"] == 0
    page(
        source, SOURCE + "-new", link.replace("idx=2", "idx=3"), stamp="2024-01-05", verified=False
    )
    assert scan("incremental")["error"] == "invalid_campus_page"
    page(source, SOURCE + "-new", link.replace("idx=2", "idx=3"), stamp="2024-01-05")
    assert scan("incremental")["inserted"] == 1
    assert "inserted" not in scan("incremental")


def test_reprint_requires_title_publisher_and_date_or_explicit_attribution(
    archive, catalog, tmp_path
):
    original = Post(ACCOUNT.mp_id, SHORT, TITLE, timestamp(DATE), timestamp(DATE))
    with archive:
        save_post(archive, original, "wechatmp")
    path = tmp_path / "campus.sqlite"
    markup = f"""<title>{TITLE}</title><b id="js_name">{ACCOUNT.name}</b>
      <span id="publish_time">{DATE}</span><div id="js_content"><p>{"活动回顾" * 40}</p></div>"""
    for i, body in enumerate(
        (
            markup.replace(DATE, "2024-01-08"),
            markup.replace(ACCOUNT.name, "其他人"),
            markup.replace(TITLE, "标题不一致"),
            markup,
        )
    ):
        page(path, SOURCE + str(i), body, stamp=f"2024-02-0{i + 1}")
    res = import_campus(archive, path, catalog, [ACCOUNT], mode="backfill")[0]
    assert res["updated"] == 1
    row = archive.execute("select * from posts").fetchone()
    assert (
        row["url"] == SHORT
        and row["published"] == original.published
        and row["campus_url"] == SOURCE + "3"
    )
    post = row_post(row)
    assert SOURCE + "3" in document(ACCOUNT, post).body_markdown
    assert "活动回顾" in post.body


def upstream(path):
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""CREATE TABLE feeds(id TEXT PRIMARY KEY,mp_name TEXT);
         CREATE TABLE articles(id TEXT PRIMARY KEY,mp_id TEXT,title TEXT,pic_url TEXT,publish_time INTEGER,updated_at INTEGER);""")
        db.executemany(
            "INSERT INTO feeds VALUES (?,?)", [(ACCOUNT.mp_id, ACCOUNT.name), (OTHER, "未登记")]
        )
        db.executemany(
            "INSERT INTO articles VALUES (?,?,?,?,?,?)",
            [
                ("example12", ACCOUNT.mp_id, TITLE, "", 1700000000, 1700000000),
                ("example13", OTHER, "另一个账号", "", 1700000001, 1700000001),
            ],
        )


def test_incremental_hook_is_opt_in_scoped_and_uses_existing_outbox(
    tmp_path, catalog, monkeypatch, capsys
):
    source = tmp_path / "wewe.sqlite"
    upstream(source)
    monkeypatch.setattr("ustc_crawler.cli.run_crawl", lambda options: {"errors": 0})
    data = tmp_path / "data"
    data.mkdir()
    conf = data / "wechat-refresh.json"

    def crawl(*opts):
        status = main(
            ["crawl", "--data-dir", str(data), "--db", str(data / "crawler.sqlite"), *opts]
        )
        return status, json.loads(capsys.readouterr().out)

    assert "wechat" not in crawl("--incremental")[1]
    conf.write_text(json.dumps({"catalog": "../catalog.csv", "archives": ["../wewe.sqlite"]}))
    for args in (
        (),
        ("--incremental", "--source", "one"),
        ("--incremental", "--secondary-sources", "2"),
    ):
        assert "wechat" not in crawl(*args)[1]
    assert not (data / "wechat.sqlite").exists()
    assert crawl("--incremental")[1]["wechat"]["queued"] == 1
    assert crawl("--incremental")[1]["wechat"]["queued"] == 0
    with closing(sqlite3.connect(data / "crawler.sqlite")) as db:
        assert db.execute("select count(*) from sync_outbox").fetchone()[0] == 1
    with open_archive(data / "wechat.sqlite", read_only=True) as db:
        assert [row[0] for row in db.execute("select mp_id from accounts")] == [ACCOUNT.mp_id]
    with closing(sqlite3.connect(source)) as db, db:
        db.execute(
            "update articles set title='更新后的文章',updated_at=1700000100 where mp_id=?",
            (ACCOUNT.mp_id,),
        )
    assert refresh(data, conf)["queued"] == 1
    conf.write_text(
        json.dumps(
            {"catalog": "../catalog.csv", "archives": ["../missing.sqlite", "../wewe.sqlite"]}
        )
    )
    status, report = crawl("--incremental")
    assert status == 2 and report["wechat"]["errors"] == 1 and report["wechat"]["queued"] == 0
    assert not (tmp_path / "missing.sqlite").exists()
    conf.write_text('{"unknown":"never log this"}')
    status, report = crawl("--incremental")
    assert status == 2 and "never log" not in str(report)


def we_mp_export(path):
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
            CREATE TABLE feeds(id TEXT, mp_name TEXT);
            CREATE TABLE articles(id TEXT PRIMARY KEY, mp_id TEXT, title TEXT, pic_url TEXT,
                publish_time INTEGER, url TEXT, status INTEGER, updated_at_millis INTEGER,
                content_html TEXT, content TEXT, description TEXT);
            INSERT INTO feeds VALUES ('MP_WXS_FEATURED_ARTICLES','精选文章');
            INSERT INTO feeds VALUES ('MP_WXS_9876543210','另一个公众号');
            INSERT INTO articles VALUES ('unattributed','MP_WXS_FEATURED_ARTICLES','精选','','',
                '',1,0,'','','');
        """)
        db.execute("INSERT INTO feeds VALUES (?,?)", (ACCOUNT.mp_id, ACCOUNT.name))
        db.executemany(
            "INSERT INTO articles VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            [
                (
                    f"1234567890-{i}_1",
                    ACCOUNT.mp_id,
                    TITLE,
                    "",
                    1700000000 + i,
                    SHORT + str(i),
                    1,
                    1700000000000 + i,
                    "",
                    "",
                    "摘要",
                )
                for i in range(1, 4)
            ],
        )


def test_weread_latest_uses_fetch_time_only_for_incremental_progress(archive, tmp_path):
    source = tmp_path / "we-mp.sqlite"
    we_mp_export(source)
    token = "example~with_underscore"
    legacy_link = "https://mp.weixin.qq.com/s/" + token
    link = legacy_link.replace("~", "_")
    key = "1234567890-1234567890_" + token
    cover = "https://mmbiz.qpic.cn/public/image"
    with closing(sqlite3.connect(source)) as db, db:
        db.execute(
            """
            INSERT INTO articles VALUES (?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                key,
                ACCOUNT.mp_id,
                TITLE,
                cover,
                1797353005,
                legacy_link,
                1,
                1797353009608.84,
                '<p>正文</p><img src="/files/image">',
                f'<p>正文</p><img src="{cover}">',
                "",
            ),
        )
    first = import_archive(archive, source, [ACCOUNT.mp_id], mode="backfill")[0]
    assert first["complete"] and first["inserted"] == 4
    body = row_post(archive.execute("SELECT * FROM posts WHERE url=?", (link,)).fetchone())
    assert body.published == body.updated == 0
    assert cover in body.body and "/files/image" not in body.body
    assert not document(ACCOUNT, body).published_at
    assert (
        archive.execute("SELECT observed FROM posts WHERE url=?", (link,)).fetchone()[0]
        == 1797353009608
    )
    with archive:
        save_post(archive, Post(ACCOUNT.mp_id, link, TITLE, 1700000000, 1700000000), "wechatmp")
    with closing(sqlite3.connect(source)) as db, db:
        db.execute("UPDATE articles SET url=? WHERE id=?", (link, key))
    replay = import_archive(archive, source, [ACCOUNT.mp_id], mode="incremental", recheck=10)[0]
    assert replay["complete"] and not replay.get("updated")
    assert (
        archive.execute("SELECT published FROM posts WHERE url=?", (link,)).fetchone()[0]
        == 1700000000
    )
    with closing(sqlite3.connect(source)) as db, db:
        db.execute("UPDATE articles SET url=? WHERE id=?", (SHORT, key))
    bad = import_archive(archive, source, [ACCOUNT.mp_id], mode="incremental")[0]
    assert bad["error"] == "invalid_input"


def test_we_mp_refresh_revisits_old_bodies_and_tombstones_without_a_new_timestamp(
    tmp_path, catalog
):
    source = tmp_path / "we-mp.sqlite"
    we_mp_export(source)
    data = tmp_path / "data"
    data.mkdir()
    conf = data / "wechat-refresh.json"
    conf.write_text(
        json.dumps(
            {"catalog": "../catalog.csv", "archives": ["../we-mp.sqlite"], "recheck_per_account": 1}
        )
    )
    with open_archive(data / "wechat.sqlite") as ledger:
        register(ledger, [ACCOUNT])
        # A different permalink was observed for this same publisher, message and item.
        with ledger:
            save_post(
                ledger,
                Post(ACCOUNT.mp_id, SHORT, TITLE, 1700000001, 1700000001, aid="2_1"),
                "wechatmp",
            )
    first = refresh(data, conf)
    assert first["queued"] == 3 and first["rechecked"] == 1
    with closing(sqlite3.connect(source)) as db, db:
        db.execute("UPDATE articles SET status=6 WHERE id='1234567890-2_1'")
    interim = refresh(data, conf)
    assert interim["deferred"] == 1 and interim["queued"] == 0
    with closing(sqlite3.connect(source)) as db, db:
        db.execute(
            "UPDATE articles SET status=1,content_html=' ',content='<p>补齐的原文</p>' WHERE id='1234567890-2_1'"
        )
        db.execute("UPDATE articles SET status=1000 WHERE id='1234567890-1_1'")
        db.execute(
            "INSERT INTO articles SELECT '1234567890-4_1',mp_id,'新到文章','',1700000010,?,1,1700000000010,'','','' FROM articles WHERE id='1234567890-3_1'",
            (SHORT + "4",),
        )
    # New arrivals do not wait for the separate scan to wrap around.
    new = refresh(data, conf)
    assert new["inserted"] == new["queued"] == new["rechecked"] == 1
    # The fourth key arrived during this pass. It must not delay the wrap.
    assert refresh(data, conf)["queued"] == 1  # deletion
    assert refresh(data, conf)["queued"] == 1  # delayed body
    assert refresh(data, conf)["queued"] == 0
    with open_archive(data / "wechat.sqlite", read_only=True) as ledger:
        assert list(map(tuple, ledger.execute("SELECT mp_id FROM accounts"))) == [(ACCOUNT.mp_id,)]
        assert ledger.execute("SELECT count(*) FROM posts").fetchone()[0] == 4
        assert ledger.execute("SELECT state FROM posts WHERE aid='1_1'").fetchone()[0] == "deleted"
        recovered = row_post(ledger.execute("SELECT * FROM posts WHERE aid='2_1'").fetchone())
        assert recovered.url == SHORT and recovered.body == "<p>补齐的原文</p>"
        assert recovered.published == 1700000001
        assert ledger.execute("SELECT count(*) FROM posts WHERE aid='4_1'").fetchone()[0] == 1
    with closing(sqlite3.connect(data / "crawler.sqlite")) as db:
        assert db.execute("SELECT count(*) FROM sync_outbox").fetchone()[0] == 6


def test_we_mp_recheck_resumes_independently_and_only_advances_a_valid_page(archive, tmp_path):
    source = tmp_path / "input.sqlite"
    we_mp_export(source)

    def read(**kwargs):
        return import_archive(
            archive, source, [ACCOUNT.mp_id], mode="incremental", recheck=1, **kwargs
        )[0]

    partial = import_archive(archive, source, [ACCOUNT.mp_id], mode="backfill", limit=1)[0]
    assert not partial["complete"]
    assert read()["rechecked"] == 1
    with closing(sqlite3.connect(source)) as db, db:
        db.execute("UPDATE articles SET url=? WHERE id='1234567890-2_1'", ("invalid",))
    bad = read()
    assert bad["error"] == "invalid_input" and bad["rechecked"] == 0
    with closing(sqlite3.connect(source)) as db, db:
        db.execute(
            "UPDATE articles SET url=?,content='<p>修复</p>' WHERE id='1234567890-2_1'",
            (SHORT + "2",),
        )
    assert read()["updated"] == 1
    backfill = import_archive(archive, source, [ACCOUNT.mp_id], mode="backfill")[0]
    assert backfill["complete"] and backfill["scanned"] == 2
    assert read(restart=True)["rechecked"] == 1


def test_we_mp_recheck_is_bounded_and_separate_from_backfill(archive, tmp_path):
    source = tmp_path / "input.sqlite"
    we_mp_export(source)
    for mode, size in [("backfill", 1), ("incremental", -1), ("incremental", 1001)]:
        with pytest.raises(ValueError):
            import_archive(archive, source, [], mode=mode, recheck=size)
    with closing(sqlite3.connect(source)) as db, db:
        db.execute("UPDATE articles SET id='9876543210-2_1' WHERE id='1234567890-2_1'")
    report = import_archive(archive, source, [], mode="incremental", recheck=1)
    assert report[0]["error"] == "invalid_input" and "rechecked" not in report[0]


@pytest.mark.parametrize("state", [3, 5, 6])
def test_we_mp_transient_fetch_state_keeps_public_content(archive, tmp_path, state):
    source = tmp_path / "input.sqlite"
    we_mp_export(source)
    with closing(sqlite3.connect(source)) as db, db:
        db.execute("UPDATE articles SET content_html='<p>已经归档</p>'")
    import_archive(archive, source, [ACCOUNT.mp_id], mode="incremental")
    with closing(sqlite3.connect(source)) as db, db:
        db.execute(
            "UPDATE articles SET status=?,content_html='',updated_at_millis=1800000000000", (state,)
        )
    scan = import_archive(archive, source, [ACCOUNT.mp_id], mode="incremental")[0]
    assert scan["deferred"] == 3 and scan["complete"]
    assert inventory(archive, [ACCOUNT])[0]["bodies"] == 3


def test_picture_posts_keep_original_slides_and_prefer_wide_cover(archive, tmp_path):
    path = tmp_path / "archive.sqlite"
    square = "https://mmbiz.qpic.cn/square/0"
    wide = "https://mmbiz.qpic.cn/wide/0"
    first = "https://mmbiz.qpic.cn/first/0"
    second = "https://mmbiz.qpic.cn/second/0"
    pictures = [{"cdn_url": url} for url in (first, second, first, "https://example.org/outside")]
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE source_accounts(csv_fakeid TEXT,name TEXT)")
        db.execute("INSERT INTO source_accounts VALUES (?,?)", (BIZ, ACCOUNT.name))
        db.execute("""CREATE TABLE articles(fakeid TEXT,article_key TEXT,last_seen_at INTEGER,
            title TEXT,link TEXT,digest TEXT,cover TEXT,author_name TEXT,update_time INTEGER,create_time INTEGER,sent_time INTEGER,raw_json TEXT)""")
        for n, flags in enumerate(
            (
                {},
                {"item_show_type": 8},
                {"item_show_type": 8, "is_pay_subscribe": 1},
                {"item_show_type": 8, "checking": 1},
                {"item_show_type": 8, "is_deleted": 1},
            )
        ):
            raw = json.dumps(
                {"article": {"pic_cdn_url_16_9": wide, "share_imageinfo": pictures, **flags}}
            )
            db.execute(
                "INSERT INTO articles VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    BIZ,
                    str(n),
                    100,
                    TITLE,
                    SHORT + str(n),
                    "文字说明",
                    square,
                    "",
                    1700000000,
                    1700000000,
                    1700000000,
                    raw,
                ),
            )
    assert import_archive(archive, path, [], mode="backfill")[0]["inserted"] == 5
    posts = [row_post(r) for r in archive.execute("SELECT * FROM posts ORDER BY url")]
    assert posts[0].cover == wide and not posts[0].body
    gallery = posts[1]
    assert gallery.cover == first and gallery.gallery_size == 3
    doc = document(ACCOUNT, gallery)
    assert doc.extraction_method == "wechat-gallery" and doc.body_text == "文字说明"
    assert len(doc.images) == 2 and doc.body_html.count(first) == 2
    assert "outside" not in doc.body_html and doc.body_markdown.count("![") == 3
    assert all(not p.body and not p.cover and not p.gallery_size for p in posts[2:])
    stats = inventory(archive, [ACCOUNT])[0]
    assert stats["galleries"] == 1 and stats["gallery_images"] == 3 and not stats["bodies"]
