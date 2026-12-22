import base64
import hashlib
import json
import sqlite3
from contextlib import closing, nullcontext
from unittest.mock import Mock
from urllib.parse import urlsplit

import httpx
import pytest
from botocore.exceptions import ClientError, EndpointConnectionError

from ustc_crawler.sync import r2_images as images

URL = "https://news.example.org/Article/Image.png?x=1"
DIGEST = hashlib.sha256(URL.encode()).hexdigest()
PNG = b"\x89PNG\r\n\x1a\nexample"


def test_revisit_pending_and_skip_unregistered_images():
    with closing(sqlite3.connect(":memory:")) as db:
        images.initialize(db)
        db.execute("CREATE TABLE sync_outbox(created_at, payload_json, source_json, status)")
        item = json.dumps({"publicationType": "news", "imageSources": {DIGEST: URL, "a" * 64: URL}})
        db.execute("INSERT INTO sync_outbox VALUES ('2026-12-19',?,'{}','pending')", (item,))
        images.enqueue(db, db)
        assert not db.execute("SELECT 1 FROM r2_sources").fetchall()
        db.execute("UPDATE sync_outbox SET status='acked'")
        images.enqueue(db, db)
        images.enqueue(db, db)
        assert db.execute("SELECT hash,url FROM r2_sources").fetchall() == [(DIGEST, URL)]


@pytest.mark.parametrize("blocked", ["org", "EXAMPLE.ORG.", "NEWS.example.org"])
def test_source_block_rules_include_single_label_suffixes(blocked):
    with closing(sqlite3.connect(":memory:")) as db:
        images.initialize(db)
        db.execute("CREATE TABLE sync_outbox(created_at, payload_json, source_json, status)")
        notice = {"publicationType": "notice", "imageSources": {DIGEST: URL}}
        db.execute(
            "INSERT INTO sync_outbox VALUES ('2026-12-19',?,?,'acked')",
            (json.dumps(notice), json.dumps({"blockedHosts": [blocked]})),
        )
        images.enqueue(db, db)
        assert not db.execute("SELECT 1 FROM r2_sources").fetchone()


def test_create_only_preserves_a_racing_writer():
    bucket = object.__new__(images.ImageBucket)
    bucket.s3 = Mock()
    bucket.s3.put_object.side_effect = ClientError(
        {"Error": {"Code": "PreconditionFailed"}, "ResponseMetadata": {"HTTPStatusCode": 412}},
        "PutObject",
    )
    bucket.s3.head_object.return_value = {"ContentLength": 42, "ContentType": "image/png"}
    assert bucket.put(DIGEST, PNG, "image/png") == "already_archived"
    sent = bucket.s3.put_object.call_args.kwargs
    assert sent["IfNoneMatch"] == "*"
    assert sent["Key"] == "publications/images/url-sha256/" + DIGEST


def test_retry_upload_keeps_bytes_and_skips_origin(tmp_path, monkeypatch):
    with closing(sqlite3.connect(":memory:")) as db:
        images.initialize(db)
        db.execute("CREATE TABLE media(url,local_path,size,sha256,status)")
        (tmp_path / "r2-spool").mkdir()
        download = Mock(return_value=[PNG])
        monkeypatch.setattr(images, "download", download)
        bucket = Mock()
        bucket.exists.return_value = False
        bucket.put.side_effect = [
            EndpointConnectionError(endpoint_url="https://example.org"),
            "archived",
        ]
        job = (DIGEST, URL, "news.example.org", 0)
        with pytest.raises(RuntimeError, match="R2 put failed"):
            images.archive_one(bucket, db, db, tmp_path, job)
        assert (tmp_path / "r2-spool" / DIGEST).read_bytes() == PNG
        assert images.archive_one(bucket, db, db, tmp_path, job) == "archived"
        download.assert_called_once()
        assert not (tmp_path / "r2-spool" / DIGEST).exists()
        assert db.execute("SELECT status FROM result").fetchone() == ("archived",)


def test_html_is_not_an_image():
    with pytest.raises(images.OriginError, match="invalid_image"):
        images.raster_type(b"<html>Access denied</html>")


# Minimal marker sequences exercise framing, without claiming to decode pixels.
JPEG_FRAME = bytes.fromhex("ff c0 00 0b 08 00 01 00 01 01 01 11 00")
JPEG_SCAN = bytes.fromhex("ff da 00 08 01 01 00 00 3f 00")
JPEG_DATA = b"a\xff\x00b\xff\xd1c"
JPEG = b"\xff\xd8" + JPEG_FRAME + JPEG_SCAN + JPEG_DATA + b"\xff\xd9"


def test_jpeg_requires_the_main_end_marker_after_the_last_scan():
    # An APP thumbnail has its own EOI and can conceal a truncated main photo.
    app = b"\xff\xe1" + (len(JPEG) + 2).to_bytes(2) + JPEG
    progressive = JPEG_FRAME.replace(b"\xff\xc0", b"\xff\xc2")
    photo = b"\xff\xd8" + app + progressive + (JPEG_SCAN + JPEG_DATA) * 2 + b"\xff\xff\xd9"
    assert images.raster_type(JPEG) == "image/jpeg"
    assert images.raster_type(photo + b"trailer") == "image/jpeg"
    for stop in range(len(photo)):
        with pytest.raises(images.OriginError, match="invalid_image"):
            images.raster_type(photo[:stop])


@pytest.mark.parametrize(
    "segments",
    [
        JPEG_FRAME,  # no scan
        JPEG_SCAN,  # no frame
        JPEG_FRAME.replace(b"\x01\x01\x11", b"\x03\x01\x11") + JPEG_SCAN,
        JPEG_FRAME + JPEG_SCAN.replace(b"\x08\x01", b"\x08\x03"),
        b"\xff\xe1\x00\x01" + JPEG_FRAME + JPEG_SCAN,
        b"\xff\xd0" + JPEG_FRAME + JPEG_SCAN,  # restart outside the scan
    ],
)
def test_jpeg_rejects_inconsistent_segments_even_with_an_end_marker(segments):
    with pytest.raises(images.OriginError, match="invalid_image"):
        images.raster_type(b"\xff\xd8" + segments + b"\xff\xd9")


def test_direct_head_normalizes_raster_type_and_rejects_incomplete_metadata():
    bucket = object.__new__(images.ImageBucket)
    bucket.s3 = Mock()
    valid = {"ContentLength": images.MAX_BYTES, "ContentType": " Image/PNG ; version=1"}
    bucket.s3.head_object.return_value = valid
    assert bucket.exists(DIGEST)
    for metadata in (
        {"ContentLength": 234},
        {"ContentType": "image/jpeg"},
        {**valid, "ContentLength": 0},
        {**valid, "ContentLength": None},
        {**valid, "ContentType": None},
        {**valid, "ContentLength": images.MAX_BYTES + 1},
        {**valid, "ContentType": "text/html"},
    ):
        bucket.s3.head_object.return_value = metadata
        with pytest.raises(images.OriginError, match="existing_invalid"):
            bucket.exists(DIGEST)
    bucket.s3.put_object.assert_not_called()


@pytest.mark.parametrize("source", ["origin", "local", "spool"])
def test_direct_writer_never_uploads_a_partial_jpeg(tmp_path, monkeypatch, source):
    root = tmp_path / "data"
    spool = root / "r2-spool" / DIGEST
    spool.parent.mkdir(parents=True)
    partial = JPEG[:-2]
    bucket = Mock()
    bucket.exists.return_value = False
    download = Mock(return_value=[partial])
    monkeypatch.setattr(images, "download", download)
    with closing(sqlite3.connect(":memory:")) as db:
        images.initialize(db)
        db.execute("CREATE TABLE media(url,local_path,size,sha256,status)")
        if source == "spool":
            spool.write_bytes(partial)
        if source == "local":
            (root / "photo.jpg").write_bytes(partial)
            db.execute(
                "INSERT INTO media VALUES (?, 'data/photo.jpg', ?, ?, 'ok')",
                (URL, len(partial), hashlib.sha256(partial).hexdigest()),
            )
        job = (DIGEST, URL, "news.example.org", 0)
        assert images.archive_one(bucket, db, db, root, job) == "invalid_image"
        assert db.execute("SELECT status FROM result").fetchone() == ("invalid_image",)
        bucket.put.assert_not_called()
        assert download.call_count == int(source == "origin")
        assert not spool.exists()
        if source == "local":
            assert (root / "photo.jpg").read_bytes() == partial
            db.execute("DELETE FROM media")
        download.return_value = [JPEG]
        bucket.put.return_value = "archived"
        assert images.archive_one(bucket, db, db, root, job) == "archived"
        bucket.put.assert_called_once_with(DIGEST, JPEG, "image/jpeg")
        assert not spool.exists()


def test_direct_writer_uses_verified_local_image_and_skips_completed_work(tmp_path, monkeypatch):
    root = tmp_path / "data"
    root.mkdir()
    (root / "article.png").write_bytes(PNG)
    with closing(sqlite3.connect(root / "crawler.sqlite")) as crawler, crawler:
        crawler.execute("CREATE TABLE sync_outbox(created_at, payload_json, source_json, status)")
        crawler.execute("CREATE TABLE media(url,local_path,size,sha256,status)")
        crawler.execute(
            "INSERT INTO media VALUES (?, 'data/article.png', ?, ?, 'ok')",
            (URL, len(PNG), hashlib.sha256(PNG).hexdigest()),
        )
        for kind, url, blocked in [
            ("notice", URL, []),
            ("news", URL + "2", ["example.org"]),
            ("other", URL + "3", []),
        ]:
            payload = {
                "publicationType": kind,
                "imageSources": {hashlib.sha256(url.encode()).hexdigest(): url},
            }
            crawler.execute(
                "INSERT INTO sync_outbox VALUES ('2026-12-19', ?, ?, 'acked')",
                (json.dumps(payload), json.dumps({"blockedHosts": blocked})),
            )

    bucket = Mock()
    bucket.exists.return_value = False
    bucket.put.return_value = "archived"
    monkeypatch.setattr(images, "ImageBucket", lambda _: bucket)
    monkeypatch.setattr(images, "download", Mock(side_effect=AssertionError("unexpected fetch")))
    assert images.process(root, None, 10, 30) == {"archived": 1}
    assert not images.process(root, None, 10, 30)
    bucket.exists.assert_called_once_with(DIGEST)
    bucket.put.assert_called_once_with(DIGEST, PNG, "image/png")


def test_cooldown_survives_restart_and_blocks_other_work_for_that_host(tmp_path, monkeypatch):
    with closing(sqlite3.connect(tmp_path / "crawler.sqlite")) as crawler, crawler:
        crawler.execute("CREATE TABLE sync_outbox(created_at, payload_json, source_json, status)")
        crawler.execute("CREATE TABLE media(url,local_path,size,sha256,status)")
        sources = {hashlib.sha256(url.encode()).hexdigest(): url for url in [URL, URL + "2"]}
        payload = json.dumps({"publicationType": "news", "imageSources": sources})
        crawler.execute(
            "INSERT INTO sync_outbox VALUES ('2026-12-19', ?, '{}', 'acked')", (payload,)
        )

    bucket = Mock()
    bucket.exists.return_value = False
    deadline = images.time.time() + 3600
    download = Mock(side_effect=images.OriginError("origin_http_429", deadline))
    monkeypatch.setattr(images, "ImageBucket", lambda _: bucket)
    monkeypatch.setattr(images, "download", download)
    assert images.process(tmp_path, None, 10, 30) == {"origin_http_429": 1}
    assert not images.process(tmp_path, None, 10, 30)
    download.assert_called_once()
    bucket.put.assert_not_called()
    with closing(sqlite3.connect(tmp_path / "image-archive.sqlite")) as db:
        assert db.execute("SELECT retry_at FROM result").fetchone() == (deadline,)
        assert db.execute("SELECT host,retry_at FROM origin_cooldown").fetchone() == (
            "news.example.org",
            deadline,
        )


def _seed_source(db, name, created, status=None, retry_at=0):
    url = f"https://{name}.example.org/image.png"
    digest = hashlib.sha256(url.encode()).hexdigest()
    db.execute(
        "INSERT INTO r2_sources(hash,url,host,created) VALUES (?,?,?,?)",
        (digest, url, f"{name}.example.org", created),
    )
    if status:
        db.execute(
            "INSERT INTO result VALUES (?,?,?,?,?)",
            (images.SERVER, digest, status, retry_at, f"{name}.example.org"),
        )
    return digest, url


def _create_process_fixtures(root):
    with closing(sqlite3.connect(root / "crawler.sqlite")) as crawler, crawler:
        crawler.execute("CREATE TABLE sync_outbox(created_at,payload_json,source_json,status)")
        crawler.execute("CREATE TABLE media(url,local_path,size,sha256,status)")
    with closing(sqlite3.connect(root / "image-archive.sqlite")) as db, db:
        images.initialize(db)
        db.execute("INSERT INTO r2_cursor VALUES (1,0)")


def test_process_fairly_interleaves_new_transient_and_due_historical_jobs(tmp_path, monkeypatch):
    root = tmp_path / "data"
    root.mkdir()
    _create_process_fixtures(root)
    with closing(sqlite3.connect(root / "image-archive.sqlite")) as db, db:
        new = [_seed_source(db, f"new{i}", f"2026-12-0{5 - i}") for i in range(1, 5)]
        transient = [
            _seed_source(db, f"retry{i}", "2026-12-01", "retry", i)[0] for i in range(1, 3)
        ]
        historical = [
            _seed_source(db, "old-first", "2026-09-01", "invalid_image", 1)[0],
            _seed_source(db, "old-second", "2026-09-02", "not_published", 1)[0],
        ]

    seen = []
    sleep = Mock()
    monkeypatch.setattr(images, "ImageBucket", lambda _: object())
    monkeypatch.setattr(
        images, "archive_one", lambda _b, _d, _c, _r, job: seen.append(job[0]) or "archived"
    )
    monkeypatch.setattr(images.time, "monotonic", lambda: 0)
    monkeypatch.setattr(images.time, "sleep", sleep)

    assert images.process(root, None, 8, 30) == {"archived": 8}
    assert seen == [
        new[0][0],
        transient[0],
        historical[0],
        new[1][0],
        new[2][0],
        transient[1],
        historical[1],
        new[3][0],
    ]
    assert sleep.call_count == 7
    assert all(call.args == (2,) for call in sleep.call_args_list)


@pytest.mark.parametrize(
    ("queue", "status"), [("new", None), ("transient", "retry"), ("historical", "invalid_image")]
)
def test_candidate_pages_preserve_ties_and_exclude_cooled_hosts(queue, status):
    with closing(sqlite3.connect(":memory:")) as db:
        images.initialize(db)
        groups = [
            sorted(_seed_source(db, f"item{day}-{i}", day, status, 1)[0] for i in range(74))
            for day in ("2026-11-01", "2026-11-02")
        ]
        _seed_source(db, "cooled", "2026-11-02", status, 1)
        db.execute(
            "INSERT INTO origin_cooldown VALUES (?,?,unixepoch()+3600)",
            (images.SERVER, "cooled.example.org"),
        )
        if status:
            _seed_source(db, "future", "2026-11-02", status, 11)
        jobs = images._candidates(db, queue, 10, images.time.monotonic() + 30, 64)
        order = groups[::-1] if queue == "new" else groups
        assert [job[0] for job in jobs] == order[0] + order[1]


def test_candidate_scan_stops_at_deadline_within_page(monkeypatch):
    with closing(sqlite3.connect(":memory:")) as db:
        images.initialize(db)
        _seed_source(db, "older", "2026-11-01")
        newest, _ = _seed_source(db, "newer", "2026-11-02")
        monkeypatch.setattr(images.time, "monotonic", Mock(side_effect=[0, 1, 2]))
        assert [job[0] for job in images._candidates(db, "new", 10, 2, 64)] == [newest]


def test_fair_queue_borrows_empty_slots_without_losing_historical_work():
    new = [("new-1",), ("new-2",)]
    transient = [("retry-1",)]
    historical = [("old-1",), ("old-2",)]

    assert list(images._job_order(new, transient, historical, 5, lambda _: True)) == [
        ("new-1",),
        ("retry-1",),
        ("old-1",),
        ("new-2",),
        ("old-2",),
    ]
    assert list(images._job_order([], [], historical, 3, lambda _: True)) == historical


def test_small_limits_use_the_first_slots_of_the_weighted_cycle():
    new = [("new-1",), ("new-2",)]
    transient = [("retry-1",)]
    historical = [("old-1",)]
    ready = Mock(return_value=True)

    assert list(images._job_order(new, transient, historical, 1, ready)) == [("new-1",)]
    assert list(images._job_order(new, transient, historical, 2, ready)) == [
        ("new-1",),
        ("retry-1",),
    ]
    assert list(images._job_order(new, transient, historical, 3, ready)) == [
        ("new-1",),
        ("retry-1",),
        ("old-1",),
    ]


def test_archive_source_host_normalization_matches_public_service_rules():
    assert images._normalized_archive_host("NEWS.EXAMPLE.ORG.") == "news.example.org"
    assert images._valid_archive_source("https://news.example.org:443/icon.png", "news.example.org")
    assert not images._valid_archive_source(
        "https://news.example.org:8443/icon.png", "news.example.org"
    )
    for host in (
        "210.45.120.81",
        "210.45.120.81.",
        "210.45.120.81..",
        "images.local..",
        ".news.example.org",
        "news..example.org",
        "127.1",
        "localhost",
        "images.localhost",
        "media.internal",
        "home.arpa",
        "single-label",
    ):
        assert images._normalized_archive_host(host) is None
    assert not images._valid_archive_source(
        "https://other.example.org/image.png", "news.example.org"
    )


def test_process_skips_new_and_legacy_ip_hosts_without_blocking_dns_jobs(tmp_path, monkeypatch):
    root = tmp_path / "data"
    root.mkdir()
    _create_process_fixtures(root)
    ip_url = "https://210.45.120.81/legacy.gif"
    ipv6_url = "https://[2001:4860:4860::8888]/legacy.gif"
    new_ip_url = "https://210.45.120.82/new.gif"
    mismatch_url = "https://other.example.org/mismatch.gif"
    valid_url = "https://news.example.org/image.png"
    ip_hash = hashlib.sha256(ip_url.encode()).hexdigest()
    ipv6_hash = hashlib.sha256(ipv6_url.encode()).hexdigest()
    new_ip_hash = hashlib.sha256(new_ip_url.encode()).hexdigest()
    mismatch_hash = hashlib.sha256(mismatch_url.encode()).hexdigest()
    valid_hash = hashlib.sha256(valid_url.encode()).hexdigest()
    with closing(sqlite3.connect(root / "crawler.sqlite")) as crawler, crawler:
        payload = {
            "publicationType": "notice",
            "imageSources": {new_ip_hash: new_ip_url, valid_hash: valid_url},
        }
        crawler.execute(
            "INSERT INTO sync_outbox VALUES ('2026-12-21', ?, '{}', 'acked')",
            (json.dumps(payload),),
        )
    with closing(sqlite3.connect(root / "image-archive.sqlite")) as db, db:
        for digest, url, host in [
            (ip_hash, ip_url, "210.45.120.81"),
            (ipv6_hash, ipv6_url, "2001:4860:4860::8888"),
            (mismatch_hash, mismatch_url, "configured.example.org"),
        ]:
            db.execute(
                "INSERT INTO r2_sources(hash,url,host,created) VALUES (?,?,?,'2026-09-01')",
                (digest, url, host),
            )
            db.execute(
                "INSERT INTO result VALUES (?,?,?,?,?)",
                (images.SERVER, digest, "not_published", 0, host),
            )

    bucket = Mock()
    bucket.exists.return_value = False
    bucket.put.return_value = "archived"
    download = Mock(return_value=[PNG])
    monkeypatch.setattr(images, "ImageBucket", lambda _: bucket)
    monkeypatch.setattr(images, "download", download)

    assert images.process(root, None, 1, 30) == {"archived": 1}
    bucket.exists.assert_called_once_with(valid_hash)
    bucket.put.assert_called_once_with(valid_hash, PNG, "image/png")
    download.assert_called_once_with(valid_url, "news.example.org")
    with closing(sqlite3.connect(root / "image-archive.sqlite")) as db:
        assert db.execute("SELECT count(*) FROM r2_sources").fetchone() == (4,)
        assert (
            db.execute("SELECT 1 FROM r2_sources WHERE hash=?", (new_ip_hash,)).fetchone() is None
        )
        assert db.execute("SELECT status FROM result WHERE hash=?", (ip_hash,)).fetchone() == (
            "not_published",
        )
        assert db.execute("SELECT status FROM result WHERE hash=?", (ipv6_hash,)).fetchone() == (
            "not_published",
        )
        assert db.execute(
            "SELECT attempts FROM r2_sources WHERE hash=?", (ip_hash,)
        ).fetchone() == (0,)
        assert db.execute(
            "SELECT attempts FROM r2_sources WHERE hash=?", (ipv6_hash,)
        ).fetchone() == (0,)
        assert db.execute(
            "SELECT attempts FROM r2_sources WHERE hash=?", (mismatch_hash,)
        ).fetchone() == (0,)


def test_process_refills_after_429_cools_a_host(tmp_path, monkeypatch):
    root = tmp_path / "data"
    root.mkdir()
    _create_process_fixtures(root)
    urls = [
        ("https://first.example.org/first.png", "2026-12-03"),
        ("https://first.example.org/second.png", "2026-12-02"),
        ("https://other.example.org/other.png", "2026-12-01"),
    ]
    with closing(sqlite3.connect(root / "image-archive.sqlite")) as db, db:
        # More than two pages of the newly cooled host precede the other host.
        overflow = [(f"https://first.example.org/item-{i}.png", "2026-12-02") for i in range(140)]
        for url, created in urls + overflow:
            digest = hashlib.sha256(url.encode()).hexdigest()
            db.execute(
                "INSERT INTO r2_sources(hash,url,host,created) VALUES (?,?,?,?)",
                (digest, url, urlsplit(url).hostname, created),
            )

    bucket = Mock()
    bucket.exists.return_value = False
    bucket.put.return_value = "archived"
    deadline = images.time.time() + 3600
    download = Mock(side_effect=[images.OriginError("origin_http_429", deadline), [PNG]])
    monkeypatch.setattr(images, "ImageBucket", lambda _: bucket)
    monkeypatch.setattr(images, "download", download)
    monkeypatch.setattr(images.time, "sleep", lambda _: None)

    assert images.process(root, None, 2, 30) == {"origin_http_429": 1, "archived": 1}
    assert [call.args for call in download.call_args_list] == [
        (urls[0][0], "first.example.org"),
        (urls[2][0], "other.example.org"),
    ]
    assert [call.args[0] for call in bucket.exists.call_args_list] == [
        hashlib.sha256(urls[0][0].encode()).hexdigest(),
        hashlib.sha256(urls[2][0].encode()).hexdigest(),
    ]
    with closing(sqlite3.connect(root / "image-archive.sqlite")) as db:
        cooled_hash = hashlib.sha256(urls[1][0].encode()).hexdigest()
        assert db.execute("SELECT 1 FROM result WHERE hash=?", (cooled_hash,)).fetchone() is None


def test_process_does_not_sleep_then_start_after_budget_expired(tmp_path, monkeypatch):
    root = tmp_path / "data"
    root.mkdir()
    _create_process_fixtures(root)
    urls = [f"https://budget{i}.example.org/image.png" for i in range(2)]
    with closing(sqlite3.connect(root / "crawler.sqlite")) as crawler, crawler:
        payload = {
            "publicationType": "news",
            "imageSources": {hashlib.sha256(url.encode()).hexdigest(): url for url in urls},
        }
        crawler.execute(
            "INSERT INTO sync_outbox VALUES ('2026-12-21', ?, '{}', 'acked')",
            (json.dumps(payload),),
        )
    bucket = Mock()
    bucket.exists.return_value = False
    bucket.put.return_value = "archived"
    download = Mock(return_value=[PNG])
    sleep = Mock()
    monkeypatch.setattr(images, "ImageBucket", lambda _: bucket)
    monkeypatch.setattr(images, "download", download)
    monkeypatch.setattr(images.time, "monotonic", lambda: 0)
    monkeypatch.setattr(images.time, "sleep", sleep)

    assert images.process(root, None, 2, 1) == {"archived": 1}
    assert bucket.put.call_count == 1
    assert download.call_count == 1
    sleep.assert_not_called()


def test_large_raster_at_limit_streams_to_one_conditional_upload(tmp_path):
    # Minimal marker bytes at either end of a sparse file exercise the full scan.
    assert images.MAX_BYTES == 64 * 1024**2
    path = tmp_path / DIGEST
    with path.open("wb") as f:
        f.write(JPEG[:-2])
        f.seek(images.MAX_BYTES - 2)
        f.write(JPEG[-2:])
    bucket = object.__new__(images.ImageBucket)
    bucket.s3 = Mock()

    def upload(**kwargs):
        stream = kwargs["Body"]
        assert not isinstance(stream, bytes)
        assert stream.tell() == 0
        checksum = hashlib.md5(usedforsecurity=False)
        for block in iter(lambda: stream.read(65536), b""):
            checksum.update(block)
        assert stream.tell() == kwargs["ContentLength"] == images.MAX_BYTES
        assert base64.b64encode(checksum.digest()).decode() == kwargs["ContentMD5"]
        assert kwargs["IfNoneMatch"] == "*" and kwargs["ContentType"] == "image/jpeg"

    bucket.s3.put_object.side_effect = upload
    assert images.put_spool(bucket, path, DIGEST) == "archived"
    with path.open("r+b") as f:
        f.truncate(images.MAX_BYTES - 1)
    with pytest.raises(images.OriginError, match="invalid_image"):
        images.put_spool(bucket, path, DIGEST)
    with path.open("r+b") as f:
        f.truncate(images.MAX_BYTES + 1)
    with pytest.raises(images.OriginError, match="too_large"):
        images.put_spool(bucket, path, DIGEST)
    bucket.s3.put_object.assert_called_once()


@pytest.mark.parametrize(
    ("length", "reason"),
    [(None, "too_large"), ("65537", "too_large"), ("18", "length_mismatch")],
)
def test_incomplete_or_oversized_download_never_enters_spool(tmp_path, monkeypatch, length, reason):
    monkeypatch.setattr(images, "MAX_BYTES", 65536)
    monkeypatch.setattr(
        images.socket, "getaddrinfo", lambda *args, **kwargs: [(None,) * 4 + (("1.1.1.1", 443),)]
    )
    headers = {"Content-Length": length} if length else {}
    client = Mock()
    client.__enter__ = Mock(return_value=client)
    client.__exit__ = Mock(return_value=False)

    class Chunks(httpx.SyncByteStream):
        def __iter__(self):
            if length == "65537":
                pytest.fail("the oversized declared length should be rejected before reading")
            yield PNG
            if length is None:
                yield b"A" * 65536

    response = httpx.Response(200, headers=headers, stream=Chunks())
    client.stream.return_value = nullcontext(response)
    monkeypatch.setattr(images.httpx, "Client", lambda **kwargs: client)
    bucket = Mock()
    bucket.exists.return_value = False
    (tmp_path / "r2-spool").mkdir()
    with closing(sqlite3.connect(":memory:")) as db:
        images.initialize(db)
        db.execute("CREATE TABLE media(url,local_path,size,sha256,status)")
        assert (
            images.archive_one(bucket, db, db, tmp_path, (DIGEST, URL, "news.example.org", 0))
            == reason
        )
    bucket.put.assert_not_called()
    assert not list((tmp_path / "r2-spool").iterdir())


def test_size_retry_is_once_scoped_and_honors_cooldown():
    with closing(sqlite3.connect(":memory:")) as db:
        images.initialize(db)
        db.execute("UPDATE r2_cursor SET last_row=? WHERE id=3", (10 * 1024**2,))
        host = "news.example.org"
        db.execute("INSERT INTO r2_sources VALUES(?,?,?,?,?)", (DIGEST, URL, host, "2025", 1))
        db.execute(
            "INSERT INTO origin_cooldown VALUES (?,?,unixepoch()+3600)", (images.SERVER, host)
        )
        for server, key, status in [
            (images.SERVER, DIGEST, "too_large"),
            (images.SERVER, "other", "origin_http_403"),
            ("other-server", DIGEST, "too_large"),
        ]:
            db.execute("INSERT INTO result VALUES(?,?,?,9999999999,?)", (server, key, status, host))
        images.initialize(db)
        assert db.execute("SELECT server,hash FROM result WHERE retry_at=0").fetchall() == [
            (images.SERVER, DIGEST)
        ]

        def due():
            return list(images._candidates(db, "historical", 1, float("inf"), 10))

        assert not due()
        db.execute("DELETE FROM origin_cooldown")
        assert due() == [(DIGEST, URL, host, 1)]
        db.execute("UPDATE result SET retry_at=9999999999")
        images.initialize(db)
        assert not due()
