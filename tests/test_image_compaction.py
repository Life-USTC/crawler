import hashlib
import io

import httpx
import pytest
from botocore.exceptions import ClientError

from ustc_crawler.sync import image_compaction as c

BODY = b"\x89PNG\r\n\x1a\n" + bytes(190)
SHA = hashlib.sha256(BODY).hexdigest()
MIME = "image/png"
URLS = ("1" * 64, "2" * 64)
G = c.Group(SHA, MIME, "image", URLS)
MEDIA = c.Group(SHA, MIME, "media", URLS[:1])


class Bucket:
    def __init__(self):
        self.items = {
            c.PREFIX + url: (BODY, MIME, {"verifiedrastertype": MIME} if i else {})
            for i, url in enumerate(URLS)
        }
        self.original = self.items.copy()
        self.writes = []

    def get_object(self, *, Bucket, Key):
        assert Bucket == c.BUCKET
        if Key not in self.items:
            raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
        data, mime, meta = self.items[Key]
        return dict(
            Body=io.BytesIO(data),
            ContentLength=len(data),
            ContentType=mime,
            Metadata=meta,
            ETag=c.etag(data),
        )

    def put_object(
        self, *, Bucket, Key, Body, ContentLength, ContentMD5, ContentType, Metadata, **condition
    ):
        assert Bucket == c.BUCKET and ContentLength == len(Body) and ContentMD5
        if Key in self.items:
            assert (Key.startswith(c.PREFIX) or Key == MEDIA.target) and condition == {
                "IfMatch": c.etag(self.items[Key][0])
            }
        else:
            assert Key == G.target and condition == {"IfNoneMatch": "*"}
        self.writes.append(Key)
        self.items[Key] = (Body, ContentType, Metadata)


@pytest.fixture
def bucket(monkeypatch):
    b = Bucket()
    monkeypatch.setattr(c.refs, "reader_supports_content_references", lambda server: True)
    monkeypatch.setattr(c.refs, "public_media_matches", lambda server, ref: True)

    def public(url, mime, body, **kwargs):
        assert url in URLS and mime == MIME and body == BODY
        data, content, meta = b.items[c.PREFIX + url]
        if content == c.refs.REFERENCE_TYPE:
            assert data == SHA.encode()
            data, content, _ = b.items[
                c.refs.content_target_key(meta["target-kind"], data.decode())
            ]
        assert (data, content) == (BODY, MIME)
        return 200

    monkeypatch.setattr(c, "public", public)
    return b


def test_group_gate_apply_resume_and_rollback(bucket, tmp_path, monkeypatch):
    path = tmp_path / "receipt"
    saving = len(BODY) - 128
    assert c.compact(bucket, G) == {"candidate_bytes": saving, "verified": 2}
    assert not bucket.writes
    monkeypatch.setattr(c.refs, "reader_supports_content_references", lambda server: False)
    with pytest.raises(c.Conflict, match="deployed"):
        c.compact(bucket, G, apply=path)
    assert not bucket.writes and not path.exists()
    monkeypatch.setattr(c.refs, "reader_supports_content_references", lambda server: True)
    assert c.compact(bucket, G, apply=path) == {"replaced": 2, "net_payload_bytes_saved": saving}
    assert not path.stat().st_mode & 0o077
    assert bucket.writes == [G.target, *bucket.original]
    assert c.compact(bucket, G, apply=path)["replaced"] == 0
    assert len(bucket.writes) == 3
    with pytest.raises(c.Conflict, match="group mismatch"):
        c.compact(bucket, MEDIA, rollback=path)
    monkeypatch.setattr(c.refs, "reader_supports_content_references", lambda server: False)
    c.compact(bucket, G, rollback=path)
    assert bucket.original.items() <= bucket.items.items()
    assert G.target in bucket.items


def test_media_must_match_and_be_public(bucket, tmp_path, monkeypatch):
    path = tmp_path / "receipt"
    with pytest.raises(c.Conflict, match="missing media"):
        c.compact(bucket, MEDIA, apply=path)
    bucket.items[MEDIA.target] = (BODY, MIME, {"kind": "media", "sha256": SHA})
    monkeypatch.setattr(c.refs, "public_media_matches", lambda server, ref: False)
    with pytest.raises(c.Conflict, match="no longer public"):
        c.compact(bucket, MEDIA, apply=path)
    assert not bucket.writes and not path.exists()
    monkeypatch.setattr(c.refs, "public_media_matches", lambda server, ref: True)
    assert c.compact(bucket, MEDIA, apply=path)["replaced"] == 1
    assert bucket.writes == [c.PREFIX + URLS[0]]
    del bucket.items[MEDIA.target]
    c.compact(bucket, MEDIA, rollback=path)
    assert bucket.items == bucket.original


@pytest.mark.parametrize(
    "problem", ["transformed", "foreign", "wrong_bytes", "wrong_type", "chained", "wrong_target"]
)
def test_reject_changed_or_ineligible(bucket, problem, tmp_path):
    key = c.PREFIX + URLS[1]
    if problem == "transformed":
        bucket.items[key] = (BODY, MIME, {"transform": "webp-lossless-v1"})
    if problem == "foreign":
        bucket.items[key] = (SHA.encode(), c.refs.REFERENCE_TYPE, {"image-ref": SHA})
    if problem == "wrong_bytes":
        bucket.items[key] = (BODY + b"x", MIME, {})
    if problem == "wrong_type":
        bucket.items[key] = (BODY, "image/jpeg", {})
    if problem == "chained":
        bucket.items[G.target] = (SHA.encode(), c.refs.REFERENCE_TYPE, {})
    if problem == "wrong_target":
        bucket.items[G.target] = (BODY, MIME, {"kind": "media", "sha256": SHA})
    with pytest.raises(c.Conflict):
        c.compact(bucket, G, apply=tmp_path / "receipt")
    assert not bucket.writes


def test_failed_public_readback_restores_both(bucket, tmp_path, monkeypatch):
    def fail(url, mime, data, **kwargs):
        if url == URLS[1] and bucket.items[c.PREFIX + url][1] == c.refs.REFERENCE_TYPE:
            raise c.Conflict("failed readback")

    monkeypatch.setattr(c, "public", fail)
    with pytest.raises(c.Conflict, match="failed readback"):
        c.compact(bucket, G, apply=tmp_path / "receipt")
    assert bucket.original.items() <= bucket.items.items()


def test_race_preserves_other_writer_and_rolls_back_first(bucket, tmp_path, monkeypatch):
    key = c.PREFIX + URLS[1]

    def change(url, mime, data, **kwargs):
        if url == URLS[0] and len(bucket.writes) == 2:
            bucket.items[key] = (BODY + b"changed", MIME, {})

    monkeypatch.setattr(c, "public", change)
    with pytest.raises(c.Conflict):
        c.compact(bucket, G, apply=tmp_path / "receipt")
    assert bucket.items[key][0] == BODY + b"changed"
    assert bucket.items[c.PREFIX + URLS[0]] == bucket.original[c.PREFIX + URLS[0]]


def test_singleton_must_reuse_payload(bucket, tmp_path):
    with pytest.raises(c.Conflict, match="no net saving"):
        c.compact(bucket, c.Group(SHA, MIME, "image", URLS[:1]), apply=tmp_path / "receipt")
    assert not bucket.writes


@pytest.mark.parametrize(
    "kind,urls", [("backup", URLS), ("image", ()), ("image", URLS * 2), ("image", ("../",))]
)
def test_reject_bad_group(kind, urls):
    with pytest.raises(c.Conflict):
        c.Group(SHA, MIME, kind, urls)


@pytest.mark.parametrize("bad", [None, "short", "extra", "denied", "wrong"])
def test_public_response(monkeypatch, bad):
    def response(req):
        assert req.url.path == "/api/publications/images/" + URLS[0]
        assert req.headers["cache-control"] == "no-cache"
        data = {"short": BODY[:-1], "extra": BODY + b"x", "wrong": BODY[::-1]}.get(bad, BODY)
        return httpx.Response(
            403 if bad == "denied" else 200,
            headers={"content-type": MIME},
            stream=httpx.ByteStream(data),
        )

    client = httpx.Client(transport=httpx.MockTransport(response))
    monkeypatch.setattr(
        c.httpx,
        "stream",
        lambda method, url, params, headers, **kw: client.stream(
            method, url, params=params, headers=headers
        ),
    )
    with client:
        if bad:
            with pytest.raises(c.Conflict):
                c.public(URLS[0], MIME, BODY)
        else:
            c.public(URLS[0], MIME, BODY)


def test_interrupted_write_can_resume_exact_group(bucket, tmp_path, monkeypatch):
    path = tmp_path / "journal"
    put = bucket.put_object

    def crash(**kw):
        put(**kw)
        if len(bucket.writes) == 2:
            raise KeyboardInterrupt

    monkeypatch.setattr(bucket, "put_object", crash)
    with pytest.raises(KeyboardInterrupt):
        c.compact(bucket, G, apply=path)
    assert bucket.items[c.PREFIX + URLS[0]][1] == c.refs.REFERENCE_TYPE
    assert c.compact(bucket, G, apply=path)["replaced"] == 1
    assert bucket.writes == [G.target, *bucket.original]
    path.write_bytes(path.read_bytes()[:-1])
    with pytest.raises(c.Conflict, match="digest"):
        c.compact(bucket, G, rollback=path)
    assert len(bucket.writes) == 3


def test_rollback_does_not_overwrite_foreign_marker(bucket, tmp_path):
    path = tmp_path / "receipt"
    c.compact(bucket, G, apply=path)
    key = c.PREFIX + URLS[1]
    bucket.items[key][2]["target-kind"] = "media"
    with pytest.raises(ExceptionGroup, match="incomplete recovery"):
        c.compact(bucket, G, rollback=path)
    assert bucket.items[key][2]["target-kind"] == "media"
    assert bucket.items[c.PREFIX + URLS[0]] == bucket.original[c.PREFIX + URLS[0]]


def test_refuse_when_rollout_changes(bucket, tmp_path, monkeypatch):
    calls = iter((True, False))
    monkeypatch.setattr(c.refs, "reader_supports_content_references", lambda _: next(calls))
    with pytest.raises(c.Conflict, match="reader changed"):
        c.compact(bucket, G, apply=tmp_path / "receipt")
    assert bucket.writes == [G.target]
    assert bucket.original.items() <= bucket.items.items()


SHARED = c.Group(SHA, MIME, "shared", URLS[:1])


@pytest.fixture
def shared(bucket, monkeypatch):
    bucket.items[MEDIA.target] = (BODY, MIME, {"kind": "media", "sha256": SHA})
    monkeypatch.setattr(c, "media_reader_ready", lambda: True)
    monkeypatch.setattr(c, "public", lambda key, *args, **kw: 404 if key == "media" else 200)

    class Pages:
        def paginate(self, **kwargs):
            assert kwargs == dict(Bucket=c.BUCKET, Prefix=c.PREFIX)
            for key, (data, _, _) in bucket.items.items():
                if key.startswith(c.PREFIX):
                    yield {"Contents": [dict(Key=key, Size=len(data), ETag=c.etag(data))]}

    bucket.get_paginator = lambda op: Pages()
    return bucket


def test_independent_visibility_with_hidden_media(shared, tmp_path):
    before = shared.items.copy()
    receipt = tmp_path / "receipt"
    assert c.compact(shared, SHARED)["candidate_bytes"] == len(BODY) - 128
    assert not shared.writes
    assert c.compact(shared, SHARED, apply=receipt)["replaced"] == 2
    assert shared.items[MEDIA.target] == shared.items[c.PREFIX + URLS[0]]
    assert shared.items[MEDIA.target][2]["target-kind"] == "image"
    assert shared.items[G.target][0] == BODY
    c.compact(shared, SHARED, rollback=receipt)
    assert before.items() <= shared.items.items()


def test_no_media_marker_without_readiness(shared, monkeypatch, tmp_path):
    monkeypatch.setattr(c, "media_reader_ready", lambda: False)
    with pytest.raises(c.Conflict, match="media reader"):
        c.compact(shared, SHARED, apply=tmp_path / "receipt")
    assert not shared.writes


def test_no_indirect_media_chain(shared, tmp_path):
    shared.items[c.PREFIX + URLS[1]] = (SHA.encode(), c.refs.REFERENCE_TYPE, c.marker(MEDIA, BODY))
    with pytest.raises(c.Conflict, match="already targeted"):
        c.compact(shared, SHARED)
    with pytest.raises(c.Conflict, match="already targeted"):
        c.compact(shared, SHARED, apply=tmp_path / "receipt")
    assert not shared.writes


def test_unexpected_media_visibility_restores_both(shared, monkeypatch, tmp_path):
    before = shared.items.copy()

    def changed(key, *args, after_write=False):
        return 404 if key == "media" and not after_write else 200

    monkeypatch.setattr(c, "public", changed)
    with pytest.raises(c.Conflict, match="visibility changed"):
        c.compact(shared, SHARED, apply=tmp_path / "receipt")
    assert before.items() <= shared.items.items()


def test_reviewed_batch_is_resumable(shared, tmp_path):
    folder = tmp_path / "recovery"
    folder.mkdir(mode=0o700)
    assert list(c.run_batch(shared, [SHARED])) == [
        dict(sha256=SHA, candidate_bytes=len(BODY) - 128, verified=2)
    ]
    assert not shared.writes
    assert list(c.run_batch(shared, [SHARED], apply=folder))[0]["replaced"] == 2
    assert list(c.run_batch(shared, [SHARED], apply=folder))[0]["replaced"] == 0
    assert list(c.run_batch(shared, [SHARED], rollback=folder))[0]["restored"] == 2
    assert (folder / SHA).stat().st_mode & 0o077 == 0


@pytest.mark.parametrize("groups", [[], [G, G], [G, MEDIA], [G] * 129])
def test_invalid_batch_never_writes(bucket, tmp_path, groups):
    with pytest.raises(c.Conflict):
        list(c.run_batch(bucket, groups, apply=tmp_path))
    assert not bucket.writes


def test_manifest_cli_defaults_to_dry_run(bucket, tmp_path, monkeypatch, capsys):
    import json
    import sys
    from unittest.mock import Mock

    manifest = tmp_path / "groups.json"
    manifest.write_text(json.dumps([dict(sha256=SHA, mime=MIME, urls=URLS)]))
    session = Mock()
    session.return_value.client.return_value = bucket
    monkeypatch.setattr(c.boto3, "Session", session)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "ustc-r2-compact",
            "--account",
            "a" * 32,
            "--profile",
            "audit",
            "--target",
            "image",
            str(manifest),
        ],
    )
    c.main()
    assert not bucket.writes
    assert json.loads(capsys.readouterr().out)["verified"] == 2


def test_resume_requires_original_public_visibility(shared, tmp_path, monkeypatch):
    path = tmp_path / "receipt"

    def interrupt(key, *args, after_write=False):
        if key == "media" and after_write:
            raise KeyboardInterrupt
        return 200

    monkeypatch.setattr(c, "public", interrupt)
    with pytest.raises(KeyboardInterrupt):
        c.compact(shared, SHARED, apply=path)
    assert shared.items[MEDIA.target][1] == c.refs.REFERENCE_TYPE

    def withdrawn(key, *args, after_write=False):
        assert after_write
        return 404 if key == "media" else 200

    monkeypatch.setattr(c, "public", withdrawn)
    with pytest.raises(c.Conflict, match="visibility changed"):
        c.compact(shared, SHARED, apply=path)
    assert len(shared.writes) == 3


def test_exclusive_archiver_lock(tmp_path):
    with pytest.raises(FileNotFoundError), c.writer_window(tmp_path):
        pytest.fail("must not create a new lock")
    (tmp_path / "r2-images.lock").touch()
    with c.writer_window(tmp_path), pytest.raises(BlockingIOError), c.writer_window(tmp_path):
        pytest.fail("concurrent migration")
    with c.writer_window(tmp_path):
        pass
