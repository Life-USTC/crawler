import hashlib
import sqlite3
import time
from contextlib import closing
from datetime import UTC, datetime
from email.utils import format_datetime
from threading import Barrier, Event, Lock

import httpx
import pytest

from ustc_crawler.sync import image_archive


def test_image_archive_dry_run_and_resume(tmp_path, monkeypatch):
    url = "https://news.example.test/photo.png"
    digest = hashlib.sha256(url.encode()).hexdigest()
    next_hash = "f" * 64
    image = tmp_path / "photo.png"
    body = b"GIF89a" + b"original image"
    image.write_bytes(body)
    db = tmp_path / "crawler.sqlite"
    with closing(sqlite3.connect(db)) as connection:
        connection.executescript("""
            CREATE TABLE articles(url, source_id, publication_type);
            CREATE TABLE media(url, local_path, size, sha256, mime_type, status);
            CREATE TABLE article_media(article_url, image_url, created_at);
            INSERT INTO articles VALUES ('article', 'news', 'news');
        """)
        connection.execute(
            "INSERT INTO media VALUES (?,?,?,?,?,'ok')",
            (url, str(image), len(body), hashlib.sha256(body).hexdigest(), "image/png"),
        )
        connection.execute("INSERT INTO article_media VALUES ('article',?,'2026-12-01')", (url,))
        connection.commit()

    calls = []

    def respond(request):
        calls.append((request.method, request.url.path))
        if request.method == "PUT":
            assert request.headers["X-Content-SHA256"] == hashlib.sha256(body).hexdigest()
            assert request.headers["Content-Type"] == "image/gif"
            assert request.content == body
            return httpx.Response(200, json={"status": "archived"})
        if request.url.params.get("after") == digest:
            return httpx.Response(
                200,
                json={
                    "images": [{"hash": next_hash, "host": "news.example.test", "archived": True}],
                    "nextAfter": None,
                },
            )
        assert request.url.params.get("limit") == "1"
        return httpx.Response(
            200,
            json={
                "images": [{"hash": digest, "host": "news.example.test", "archived": False}],
                "nextAfter": digest,
            },
        )

    client = httpx.Client
    monkeypatch.setattr(
        image_archive.httpx,
        "Client",
        lambda **kwargs: client(**kwargs, transport=httpx.MockTransport(respond)),
    )
    options = dict(
        db=str(db),
        data_dir=str(tmp_path),
        server="https://life.example.test",
        secret="fixture",
        limit=1,
        inventory=True,
    )
    assert image_archive.archive_images(**options, dry_run=True)["local"] == 1
    assert not (tmp_path / "image-archive.sqlite").exists()
    assert image_archive.archive_images(**options)["archived"] == 1
    assert image_archive.archive_images(**options)["present_in_inventory"] == 1
    assert not image_archive.archive_images(**options).get("archived")
    assert [method for method, _ in calls] == ["GET", "GET", "PUT", "GET"]


def test_retry_only_uses_due_failures_and_records_distinct_origin_results(tmp_path, monkeypatch):
    origin = "https://life.example.test"
    state = tmp_path / "image-archive.sqlite"
    now = time.time()
    responses = {
        "a": httpx.Response(422, json={"code": "response_too_large"}),
        "b": httpx.Response(422, json={"code": "upstream_status", "upstreamStatus": 404}),
        "c": httpx.Response(422, json={"code": "content_type"}),
        "d": httpx.Response(422, json={"error": "legacy origin failure"}),
        "e": httpx.Response(502),
        "f": httpx.Response(200, json={"status": "archived"}),
    }
    with closing(sqlite3.connect(state)) as connection:
        connection.executescript("""
            CREATE TABLE result (server TEXT, hash TEXT, status TEXT, retry_at REAL, host TEXT,
                                 PRIMARY KEY(server,hash));
            CREATE TABLE checkpoint (server TEXT PRIMARY KEY, cursor TEXT);
            CREATE TABLE origin_cooldown (server TEXT, host TEXT, retry_at REAL,
                                          PRIMARY KEY(server,host));
        """)
        connection.execute("INSERT INTO checkpoint VALUES (?,?)", (origin, "f" * 64))
        connection.execute(
            "INSERT INTO origin_cooldown VALUES (?,?,?)", (origin, "cooled.example.test", now + 60)
        )
        connection.executemany(
            "INSERT INTO result VALUES (?,?,?,?,?)",
            [(origin, key * 64, "retry", now - 20, "example.test") for key in responses]
            + [
                (origin, "0" * 64, "retry", now - 40, "cooled.example.test"),
                (origin, "1" * 64, "retry", now + 60, "example.test"),
                (origin, "2" * 64, "invalid_image", now - 60, "example.test"),
                (origin, "3" * 64, "not_published", now - 60, "example.test"),
                ("https://other.example.test", "4" * 64, "retry", now - 60, "example.test"),
            ],
        )
        connection.commit()

    calls = []

    def respond(request):
        assert request.method == "POST"
        key = request.url.path.rsplit("/", 1)[-1][0]
        calls.append(key)
        return responses[key]

    client = httpx.Client
    monkeypatch.setattr(
        image_archive.httpx,
        "Client",
        lambda **kwargs: client(**kwargs, transport=httpx.MockTransport(respond)),
    )
    monkeypatch.setattr(image_archive._OriginRequestPacer, "start", lambda *_: None)
    options = dict(
        db=str(tmp_path / "unused.sqlite"),
        data_dir=str(tmp_path),
        server=origin,
        secret="fixture",
        retry_only=True,
    )
    assert image_archive.archive_images(**options, limit=2, dry_run=True)["needs_origin"] == 2
    assert not calls
    result = image_archive.archive_images(**options, limit=6)
    assert calls == list(responses)
    assert all(
        result[key] == 1
        for key in (
            "too_large",
            "origin_http_404",
            "invalid_image",
            "origin_unavailable",
            "retry",
            "archived",
        )
    )
    assert image_archive.archive_images(**options, limit=6) == {
        "status": "complete",
        "next_after": None,
    }
    with closing(sqlite3.connect(state)) as connection:
        assert connection.execute("SELECT cursor FROM checkpoint").fetchone() == ("f" * 64,)


def test_inventory_local_images_skip_completed_images_and_keep_retry_files(tmp_path):
    db = tmp_path / "crawler.sqlite"
    labels = ("old", "retry", "recent", "other", "non_public")
    urls = {label: f"https://news.example.test/{label}.png" for label in labels}
    keys = {label: hashlib.sha256(url.encode()).hexdigest() for label, url in urls.items()}
    with closing(sqlite3.connect(db)) as connection:
        connection.executescript("""
            CREATE TABLE articles(url, source_id, publication_type);
            CREATE TABLE media(url PRIMARY KEY, local_path, size, sha256, mime_type, status);
            CREATE TABLE article_media(article_url, image_url, created_at);
            INSERT INTO articles VALUES ('news', 'selected', 'news');
            INSERT INTO articles VALUES ('notice', 'other', 'notice');
            INSERT INTO articles VALUES ('private', 'selected', 'other');
        """)
        connection.executemany(
            "INSERT INTO media VALUES (?,?,1,?,'image/png','ok')",
            [(url, f"{label}.png", "a" * 64) for label, url in urls.items()],
        )
        connection.executemany(
            "INSERT INTO article_media VALUES (?,?,?)",
            [
                ("news", urls["old"], "2026-12-01"),
                ("news", urls["retry"], "2026-12-02"),
                ("news", urls["recent"], "2026-12-03"),
                ("notice", urls["other"], "2026-12-04"),
                ("private", urls["non_public"], "2026-12-05"),
                ("notice", urls["retry"], "2026-12-06"),
            ],
        )
        connection.commit()

    previous = {
        keys["old"]: ("archived", 0),
        keys["recent"]: ("already_archived", 0),
        keys["retry"]: ("retry", 1),
    }
    ordered = image_archive.local_images(db, tmp_path, "selected")
    assert list(ordered) == [keys["recent"], keys["retry"], keys["old"]]
    remaining = image_archive.local_images(db, tmp_path, "selected", previous)
    assert remaining == {keys["retry"]: ordered[keys["retry"]]}
    assert set(image_archive.local_images(db, tmp_path, None, previous)) == {
        keys["retry"],
        keys["other"],
    }


def test_inventory_local_images_keep_legacy_alias_selection(tmp_path):
    db = tmp_path / "crawler.sqlite"
    canonical = "https://news.example.test/photo.png"
    legacy = "https://news.example.test/\ufeffphoto.png"
    completed = "https://news.example.test/complete.png"
    key = hashlib.sha256(canonical.encode()).hexdigest()
    completed_key = hashlib.sha256(completed.encode()).hexdigest()
    with closing(sqlite3.connect(db)) as connection:
        connection.executescript("""
            CREATE TABLE articles(url, source_id, publication_type);
            CREATE TABLE media(url PRIMARY KEY, local_path, size, sha256, mime_type, status);
            CREATE TABLE article_media(article_url, image_url, created_at);
            INSERT INTO articles VALUES ('news', 'selected', 'news');
        """)
        connection.executemany(
            "INSERT INTO media VALUES (?,?,1,?,'image/png','ok')",
            [
                (canonical, "canonical.png", "a" * 64),
                (legacy, "legacy.png", "b" * 64),
                (completed, "completed.png", "c" * 64),
            ],
        )
        connection.executemany(
            "INSERT INTO article_media VALUES ('news',?,?)",
            [(canonical, "2026-09-01"), (legacy, "2026-09-02"), (completed, "2026-09-03")],
        )
        connection.commit()

    ordered = image_archive.local_images(db, tmp_path, "selected")
    assert ordered[key].path.name == "canonical.png"
    previous = {completed_key: ("archived", 0)}
    assert image_archive.local_images(db, tmp_path, "selected", previous) == {key: ordered[key]}


def test_inventory_resumes_at_next_pending_image_on_terminal_page(tmp_path, monkeypatch):
    keys = [digit * 64 for digit in "abcdef"]
    rows = [
        {"hash": key, "host": "news.example.test", "archived": index in {0, 2, 4}}
        for index, key in enumerate(keys)
    ]
    requested_after = []
    archived = []

    def respond(request):
        if request.method == "POST":
            archived.append(request.url.path.rsplit("/", 1)[-1])
            return httpx.Response(200, json={"status": "archived"})
        assert request.url.params.get("limit") == "6"
        after = request.url.params.get("after")
        requested_after.append(after)
        return httpx.Response(
            200,
            json={
                "images": [row for row in rows if after is None or row["hash"] > after],
                "nextAfter": None,
            },
        )

    client = httpx.Client
    monkeypatch.setattr(
        image_archive.httpx,
        "Client",
        lambda **kwargs: client(**kwargs, transport=httpx.MockTransport(respond)),
    )
    monkeypatch.setattr(image_archive, "local_images", lambda *_: {})
    monkeypatch.setattr(image_archive.time, "sleep", lambda _: None)
    options = dict(
        db=str(tmp_path / "crawler.sqlite"),
        data_dir=str(tmp_path),
        server="https://life.example.test",
        secret="fixture",
        limit=2,
        inventory=True,
        inventory_page_size=6,
        fetch_missing=True,
    )
    first = image_archive.archive_images(**options)
    assert first == {
        "status": "complete",
        "next_after": keys[4],
        "archived": 2,
        "present_in_inventory": 3,
    }
    assert archived == [keys[1], keys[3]]
    assert image_archive.archive_images(**options)["next_after"] is None
    assert archived == [keys[1], keys[3], keys[5]]
    assert image_archive.archive_images(**options) == {"status": "complete", "next_after": None}
    assert requested_after == [None, keys[4]]


def test_inventory_rejects_out_of_order_rows():
    payload = {
        "images": [
            {"hash": char * 64, "archived": False, "host": "news.example.test"} for char in "ba"
        ],
        "nextAfter": None,
    }
    with pytest.raises(ValueError, match="image_archive_cursor_did_not_advance"):
        image_archive._validate_inventory(payload, after=None, limit=2)


def test_origin_backoff_persists_across_inventory_batches(tmp_path, monkeypatch):
    keys = [char * 64 for char in "abcde"]
    hosts = ["slow.example.test", "other.example.test"] * 2 + ["slow.example.test"]
    posted = []
    now = 1_800_000_000

    def respond(request):
        if request.method == "POST":
            key = request.url.path.rsplit("/", 1)[-1]
            posted.append(key)
            if key == keys[0]:
                return httpx.Response(429, headers={"Retry-After": "120"})
            return httpx.Response(200, json={"status": "archived"})
        after = request.url.params.get("after")
        limit = int(request.url.params["limit"])
        keys_and_hosts = [(key, host) for key, host in zip(keys, hosts) if not after or key > after]
        page = keys_and_hosts[:limit]
        return httpx.Response(
            200,
            json={
                "images": [{"hash": key, "host": host, "archived": False} for key, host in page],
                "nextAfter": page[-1][0] if len(keys_and_hosts) > limit else None,
            },
        )

    client = httpx.Client
    monkeypatch.setattr(
        image_archive.httpx,
        "Client",
        lambda **kwargs: client(**kwargs, transport=httpx.MockTransport(respond)),
    )
    monkeypatch.setattr(image_archive, "local_images", lambda *_: {})
    monkeypatch.setattr(image_archive.time, "sleep", lambda _: None)
    monkeypatch.setattr(image_archive.time, "time", lambda: now)
    options = dict(
        db=str(tmp_path / "source.sqlite"),
        data_dir=str(tmp_path),
        server="https://life.example.test",
        secret="fixture",
        limit=2,
        inventory=True,
        fetch_missing=True,
    )
    assert image_archive.archive_images(**options)["retry"] == 1
    assert posted == keys[:2]
    now += 60
    second = image_archive.archive_images(**options)
    assert second["retry"] == 1
    assert second["archived"] == 1
    assert second["next_after"] == keys[3]
    assert posted == [keys[i] for i in (0, 1, 3)]
    now += 61
    third = image_archive.archive_images(**options)
    assert third["archived"] == 2
    assert third["next_after"] is None
    assert posted == [keys[i] for i in (0, 1, 3, 2, 4)]


def test_inventory_rechecks_republished_image_behind_cursor(tmp_path, monkeypatch):
    origin = "https://life.example.test"
    host = "news.example.test"
    old_key, following_key = ("a" * 64, "b" * 64)
    hostless_key = "0" * 64
    now = 1_800_000_000
    posts = []
    cursors = []

    def respond(request):
        if request.method == "POST":
            key = request.url.path.rsplit("/", 1)[-1]
            assert key == old_key
            posts.append(key)
            if len(posts) == 1:
                return httpx.Response(404)
            return httpx.Response(200, json={"status": "archived"})
        after = request.url.params.get("after")
        cursors.append(after)
        if after is None:
            return httpx.Response(
                200,
                json={
                    "images": [{"hash": old_key, "host": host, "archived": False}],
                    "nextAfter": old_key,
                },
            )
        assert after == old_key
        return httpx.Response(
            200,
            json={
                "images": [{"hash": following_key, "host": host, "archived": True}],
                "nextAfter": None,
            },
        )

    client = httpx.Client
    monkeypatch.setattr(
        image_archive.httpx,
        "Client",
        lambda **kwargs: client(**kwargs, transport=httpx.MockTransport(respond)),
    )
    monkeypatch.setattr(image_archive, "local_images", lambda *_: {})
    monkeypatch.setattr(image_archive.time, "time", lambda: now)
    options = dict(
        db=str(tmp_path / "source.sqlite"),
        data_dir=str(tmp_path),
        server=origin,
        secret="fixture",
        limit=1,
        inventory=True,
        fetch_missing=True,
    )
    first = image_archive.archive_images(**options)
    assert first["not_published"] == 1
    assert first["next_after"] == old_key

    state = tmp_path / "image-archive.sqlite"
    with closing(sqlite3.connect(state)) as db, db:
        db.execute(
            "INSERT INTO result VALUES (?,?,'not_published',0,'')",
            (origin, hostless_key),
        )
    now += image_archive.RETRY_SECONDS - 1
    second = image_archive.archive_images(**options)
    assert second["present_in_inventory"] == 1
    assert second["next_after"] is None
    assert posts == [old_key]

    now += 1
    assert image_archive.archive_images(**options).get("archived") == 1
    assert image_archive.archive_images(**options) == {"status": "complete", "next_after": None}
    assert posts == [old_key, old_key]
    assert cursors == [None, old_key]
    with closing(sqlite3.connect(state)) as db:
        assert db.execute(
            "SELECT status,retry_at,host FROM result WHERE hash=?",
            (hostless_key,),
        ).fetchone() == ("not_published", 0, "")


def test_origin_retry_after_accepts_http_date_and_falls_back_on_invalid_header():
    now = 1_800_000_000
    deadline = format_datetime(datetime.fromtimestamp(now + 180, UTC), usegmt=True)
    assert image_archive._origin_retry_at(deadline, now) == now + 180
    assert image_archive._origin_retry_at("unavailable", now) == now + 60


def test_distinct_origin_pacing_preserves_host_and_unrestricted_gaps(monkeypatch):
    now = 100.0

    def advance(seconds):
        nonlocal now
        now += seconds

    monkeypatch.setattr(image_archive.time, "monotonic", lambda: now)
    monkeypatch.setattr(image_archive.time, "sleep", advance)
    pacer = image_archive._OriginRequestPacer(2, 1.5)

    pacer.start("a.example.test")
    assert now == 100
    advance(0.25)
    pacer.finish("a.example.test")
    pacer.start("b.example.test")
    assert now == 101.5
    advance(0.25)
    pacer.finish("b.example.test")
    pacer.start("b.example.test")
    assert now == 103.5
    advance(0.5)
    pacer.finish("b.example.test")

    pacer.start("")
    assert now == 106
    advance(0.75)
    pacer.finish("")
    pacer.start("a.example.test")
    assert now == 108.75


@pytest.mark.parametrize("global_interval,expected_interval", [(None, 2), (2, 2), (3, 3)])
def test_default_or_slower_global_pacing_uses_start_times(
    monkeypatch, global_interval, expected_interval
):
    now = 100.0

    def advance(seconds):
        nonlocal now
        now += seconds

    monkeypatch.setattr(image_archive.time, "monotonic", lambda: now)
    monkeypatch.setattr(image_archive.time, "sleep", advance)
    pacer = image_archive._OriginRequestPacer(2, global_interval)
    pacer.start("")
    advance(1)
    pacer.finish("")
    pacer.start("example.test")
    assert now == 100 + expected_interval


@pytest.mark.parametrize("connection_lost", [False, True])
def test_overlapping_origins_preserve_pacing_cooldown_and_serial_fallback(
    tmp_path, monkeypatch, connection_lost
):
    keys = [digit * 64 for digit in "abcde"]
    hosts = [
        "slow.example.test",
        "SLOW.Example.Test.",
        "old.example.test",
        "redirect.example.test",
        "ok.example.test",
    ]
    inventory_rows = [
        {"hash": key, "host": host, "archived": False}
        for key, host in zip(keys, hosts, strict=True)
    ]
    first_waiting = Event()
    second_started = Event()
    active: set[str] = set()
    seen: list[tuple[str, float]] = []
    serial: list[str] = []
    lock = Lock()

    def respond(request):
        if request.method == "GET":
            return httpx.Response(200, json={"images": inventory_rows, "nextAfter": None})
        parts = request.url.path.split("/")
        if parts[-1] != "same-host":
            with lock:
                assert not active
                seen.append((parts[-1], time.monotonic()))
                serial.append(parts[-1])
            return httpx.Response(200, json={"status": "archived"})
        key = parts[-2]
        host = request.headers["X-Publication-Archive-Origin-Host"]
        assert host == hosts[keys.index(key)].lower().rstrip(".")
        with lock:
            assert host not in active and len(active) < 2
            active.add(host)
            seen.append((key, time.monotonic()))
        try:
            if key == keys[0]:
                first_waiting.set()
                assert second_started.wait(5)
                if connection_lost:
                    raise httpx.ReadError("fixture connection lost", request=request)
                return httpx.Response(429, headers={"Retry-After": "120"})
            if key == keys[2]:
                assert first_waiting.is_set() and hosts[0] in active
                second_started.set()
                return httpx.Response(404)
            if key == keys[3]:
                return httpx.Response(409)
            assert key == keys[4]
            return httpx.Response(200, json={"status": "archived"})
        finally:
            with lock:
                active.remove(host)

    client = httpx.Client
    monkeypatch.setattr(
        image_archive.httpx,
        "Client",
        lambda **kwargs: client(**kwargs, transport=httpx.MockTransport(respond)),
    )
    monkeypatch.setattr(image_archive, "local_images", lambda *_: {})
    result = image_archive.archive_images(
        db=str(tmp_path / "source.sqlite"),
        data_dir=str(tmp_path),
        server="https://life.example.test",
        secret="fixture",
        limit=5,
        inventory=True,
        fetch_missing=True,
        overlap_origins=True,
    )
    assert result == {
        "status": "complete",
        "next_after": None,
        "archived": 3,
        "retry": 2,
        "same_host_requests": 4,
        "serial_origin_fallbacks": 2,
    }
    assert set(serial) == {keys[2], keys[3]}
    assert keys[1] not in {key for key, _ in seen}
    assert all(second - first >= 0.99 for (_, first), (_, second) in zip(seen, seen[1:]))
    with closing(sqlite3.connect(tmp_path / "image-archive.sqlite")) as db:
        assert db.execute("SELECT cursor FROM checkpoint").fetchone() == (None,)
        cooldown = db.execute("SELECT host,retry_at FROM origin_cooldown").fetchone()
        assert cooldown[0] == hosts[0] and cooldown[1] > time.time()
        assert db.execute("SELECT status FROM result WHERE hash=?", (keys[1],)).fetchone() == (
            "retry",
        )


@pytest.mark.parametrize("global_interval", [1, 0.85])
def test_third_origin_slot_retains_host_exclusion_and_serial_fallback(
    tmp_path, monkeypatch, global_interval
):
    keys = [digit * 64 for digit in "abcde"]
    hosts = [
        "a.example.test",
        "b.example.test",
        "c.example.test",
        "c.example.test",
        "d.example.test",
    ]
    rows = [
        {"hash": key, "host": host, "archived": False}
        for key, host in zip(keys, hosts, strict=True)
    ]
    first_three = Barrier(3)
    active = set()
    serial = []
    started = []
    finished = []
    lock = Lock()

    def respond(request):
        if request.method == "GET":
            return httpx.Response(200, json={"images": rows, "nextAfter": None})
        parts = request.url.path.split("/")
        if parts[-1] != "same-host":
            with lock:
                assert not active
                assert time.monotonic() - max(finished) >= 1.99
                serial.append(parts[-1])
            return httpx.Response(200, json={"status": "archived"})
        key = parts[-2]
        host = request.headers["X-Publication-Archive-Origin-Host"]
        assert host == hosts[keys.index(key)]
        with lock:
            assert host not in active and len(active) < 3
            active.add(host)
            started.append((host, time.monotonic()))
        try:
            if key in keys[:3]:
                first_three.wait(5)
            if key == keys[2]:
                return httpx.Response(409)
            return httpx.Response(200, json={"status": "archived"})
        finally:
            with lock:
                active.remove(host)
                finished.append(time.monotonic())

    client = httpx.Client
    monkeypatch.setattr(
        image_archive.httpx,
        "Client",
        lambda **kwargs: client(**kwargs, transport=httpx.MockTransport(respond)),
    )
    monkeypatch.setattr(image_archive, "local_images", lambda *_: {})
    result = image_archive.archive_images(
        db=str(tmp_path / "source.sqlite"),
        data_dir=str(tmp_path),
        server="https://life.example.test",
        secret="fixture",
        limit=5,
        inventory=True,
        fetch_missing=True,
        overlap_origins=True,
        origin_interval=2,
        origin_global_interval=global_interval,
        origin_concurrency=3,
    )
    assert result == {
        "status": "complete",
        "next_after": None,
        "archived": 5,
        "same_host_requests": 5,
        "serial_origin_fallbacks": 1,
    }
    assert serial == [keys[2]]
    assert all(
        right[1] - left[1] >= global_interval - 0.01 for left, right in zip(started, started[1:])
    )
    repeated = [when for host, when in started if host == hosts[2]]
    assert repeated[1] - repeated[0] >= 1.99


@pytest.mark.parametrize(("host_interval", "global_interval"), [(2, 0.84), (1.99, 0.85)])
def test_rejects_unsupported_subsecond_origin_pacing(tmp_path, host_interval, global_interval):
    with pytest.raises(ValueError, match="invalid_image_origin_global_interval"):
        image_archive.archive_images(
            db=str(tmp_path / "source.sqlite"),
            data_dir=str(tmp_path),
            server="https://life.example.test",
            secret="fixture",
            limit=5,
            inventory=True,
            fetch_missing=True,
            overlap_origins=True,
            origin_interval=host_interval,
            origin_global_interval=global_interval,
        )


def test_bounded_inventory_preserves_the_full_scan_checkpoint(tmp_path, monkeypatch):
    origin = "https://life.example.test"
    keys = [char * 64 for char in "abcdef"]
    host = "news.example.test"
    posts = []
    queries = []

    def respond(request):
        if request.method == "POST":
            posts.append(request.url.path.rsplit("/", 1)[-1])
            return httpx.Response(200, json={"status": "archived"})
        after = request.url.params.get("after")
        queries.append(after)
        return httpx.Response(
            200,
            json={
                "images": [
                    {"hash": key, "host": host, "archived": False}
                    for key in keys
                    if after is None or key > after
                ],
                "nextAfter": None,
            },
        )

    client = httpx.Client
    monkeypatch.setattr(
        image_archive.httpx,
        "Client",
        lambda **kwargs: client(**kwargs, transport=httpx.MockTransport(respond)),
    )
    monkeypatch.setattr(image_archive, "local_images", lambda *_: {})
    monkeypatch.setattr(image_archive.time, "sleep", lambda _: None)
    options = dict(
        db=str(tmp_path / "source.sqlite"),
        data_dir=str(tmp_path),
        server=origin,
        secret="fixture",
        limit=2,
    )
    image_archive.archive_images(**options)
    state = tmp_path / "image-archive.sqlite"
    with closing(sqlite3.connect(state)) as db:
        with db:
            db.execute("INSERT INTO checkpoint VALUES (?,?)", (origin, keys[4]))
            db.executemany(
                "INSERT INTO result VALUES (?,?,'retry',0,?)",
                [(origin, key, host) for key in (keys[1], keys[5])],
            )
    bounded = dict(
        inventory=True, inventory_page_size=6, fetch_missing=True, inventory_through=keys[3]
    )
    assert image_archive.archive_images(**options, **bounded)["next_after"] == keys[1]
    assert image_archive.archive_images(**options, **bounded)["next_after"] is None
    assert image_archive.archive_images(**options, **bounded) == {
        "status": "complete",
        "next_after": None,
    }
    assert queries == [None, keys[1]]
    assert posts == [keys[i] for i in (1, 0, 2, 3)]
    with closing(sqlite3.connect(state)) as db:
        assert db.execute("SELECT cursor FROM checkpoint WHERE server=?", (origin,)).fetchone() == (
            keys[4],
        )
        assert db.execute("SELECT status FROM result WHERE hash=?", (keys[5],)).fetchone() == (
            "retry",
        )


def test_recent_registration_includes_images_without_local_files(tmp_path):
    import json
    from datetime import UTC, datetime

    db = tmp_path / "crawler.sqlite"
    now = datetime.now(UTC).isoformat()
    entries = {
        "a" * 64: "https://news.example.test/recent.png",
        "b" * 64: "https://second.example.test/recent.jpg",
    }
    with closing(sqlite3.connect(db)) as connection:
        connection.execute("CREATE TABLE sync_outbox (status, created_at, payload_json)")
        connection.executemany(
            "INSERT INTO sync_outbox VALUES (?,?,?)",
            [
                ("acked", now, json.dumps({"imageSources": entries})),
                (
                    "pending",
                    now,
                    json.dumps({"imageSources": {"c" * 64: "https://queued.test/a.png"}}),
                ),
                (
                    "acked",
                    "2020-01-01",
                    json.dumps({"imageSources": {"d" * 64: "https://old.test/a.png"}}),
                ),
            ],
        )
        connection.commit()

    assert image_archive.recent_registered_images(db) == {
        "a" * 64: "news.example.test",
        "b" * 64: "second.example.test",
    }


def test_large_local_images_are_hashed_and_rewound_without_opening_another_file(tmp_path):
    path = tmp_path / "big.png"
    with path.open("wb") as output:
        output.write(b"\x89PNG\r\n\x1a\n")
        output.truncate(image_archive.MAX_BYTES)
    with path.open("rb") as source:
        digest = hashlib.file_digest(source, "sha256").hexdigest()
    photo = image_archive.LocalImage(path, path.stat().st_size, digest, "image/png", tmp_path)
    with photo.open_verified() as body:
        assert body.tell() == 0 and body.read(8) == b"\x89PNG\r\n\x1a\n"
    assert body.closed
    with path.open("r+b") as source:
        source.seek(-1, 2)
        source.write(b"x")
    with photo.open_verified() as changed:
        assert changed is None
