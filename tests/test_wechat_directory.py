from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from functools import partial

import httpx
import pytest

from ustc_crawler.store import Store
from ustc_crawler.sync.client import IngestionSyncClient, SyncOptions
from ustc_crawler.sync.outbox import IngestionOutbox
from ustc_crawler.wechat import publish
from ustc_crawler.wechat.archive import open_archive, register, save_post
from ustc_crawler.wechat.publish import descriptor, enqueue, reconcile
from ustc_crawler.wechat.records import Account, Post
from ustc_crawler.wechat.refresh import directory_updates

CLUB = Account("MP_WXS_1234567890", "测试协会", ("test-club",))
EMPTY = Account("MP_WXS_1234567891", "测试学院")
STAMP = "2026-04-12T16:00:00+08:00"


@pytest.fixture
def directory(tmp_path):
    (tmp_path / "wechat-refresh.json").write_text(
        json.dumps({"catalog": "ids.csv", "campus": True, "publish_catalog": True})
    )
    (tmp_path / "ids.csv").write_text(
        f"id,name,aliases\n{CLUB.mp_id},{CLUB.name},test-club\n{EMPTY.mp_id},{EMPTY.name},\n"
    )
    with (
        open_archive(tmp_path / "wechat.sqlite") as db,
        closing(Store(tmp_path / "crawler.sqlite", tmp_path)) as store,
    ):
        register(db, [CLUB, EMPTY])
        yield db, store


def add_post(db, store, index):
    item = Post(CLUB.mp_id, f"https://mp.weixin.qq.com/s/article{index}", "科大", 1, 1)
    with db:
        save_post(db, item, "wechatmp")
    enqueue(db, store, [CLUB])


def claim(store, name, **kwargs):
    return IngestionOutbox(store.database).build_batch(
        run_id="run", batch_id=name, producer_version="test", observed_at=STAMP, **kwargs
    )


def test_restoring_an_album_state_needs_a_new_receipt_but_a_retry_does_not(directory):
    db, store = directory
    article = Post(CLUB.mp_id, "https://mp.weixin.qq.com/s/reverting123", "校友讲座", 1, 1)
    revisions = []
    for index, albums in enumerate([(), ("活动预告",), (), ("活动预告",)]):
        with db:
            save_post(db, replace(article, albums=albums), "wechatmp", observed=index + 1)
        old = db.execute("SELECT * FROM queued").fetchone()
        enqueue(db, store, [CLUB])
        marker = db.execute("SELECT * FROM queued").fetchone()
        if old:
            # Repeat after an interruption between the outbox and ledger commits.
            with db:
                db.execute(
                    "UPDATE queued SET seq=?, event_id=?, supersedes=?",
                    (old["seq"], old["event_id"], old["supersedes"]),
                )
            enqueue(db, store, [CLUB])
            assert db.execute("SELECT * FROM queued").fetchone() == marker
        assert reconcile(db, store.db_path, [CLUB])[0]["pending"] == 1
        batch = claim(store, f"edit-{index}")
        assert batch and len(batch.items) == 1
        item = batch.items[0]
        assert item.category == ("活动预告" if albums else "微信公众号")
        revisions.append(item.revision_hash)
        with closing(sqlite3.connect(store.db_path)) as conn, conn:
            conn.execute("UPDATE sync_batches SET status='acked'")
            conn.execute("UPDATE sync_outbox SET status='acked'")
        enqueue(db, store, [CLUB], replay=True)
        assert db.execute("SELECT * FROM queued").fetchone() == marker
        assert reconcile(db, store.db_path, [CLUB])[0]["complete"]
        assert claim(store, f"replay-{index}") is None
    assert len(set(revisions)) == 4


def test_only_live_batches_register_sources_and_replay_exactly(directory, tmp_path):
    db, store = directory
    updates = directory_updates(tmp_path, store.db_path)
    assert updates == (descriptor(CLUB), descriptor(EMPTY))
    assert claim(store, "empty", additional_sources=updates) is None
    add_post(db, store, 1)
    first = claim(store, "initial", additional_sources=updates)
    assert len(first.items) == 1
    assert first.sources == list(updates)
    assert not directory_updates(tmp_path, store.db_path)
    assert claim(store, "initial").payload_bytes() == first.payload_bytes()
    new = replace(CLUB, name="新名称", aliases=(CLUB.name,))
    with closing(sqlite3.connect(store.db_path)) as conn, conn:
        conn.execute("update sync_batches set status='acked'")
        conn.execute("update sync_outbox set status='acked'")
    with (tmp_path / "ids.csv").open("w") as output:
        output.write(f"id,name,aliases\n{new.mp_id},{new.name},{CLUB.name}\n")
    register(db, [new], curated=True)
    assert directory_updates(tmp_path, store.db_path) == (descriptor(new),)
    enqueue(db, store, [new], replay=True)
    assert claim(store, "initial").payload_bytes() == first.payload_bytes()
    assert claim(store, "no-article", additional_sources=(descriptor(new),)) is None
    # An old immutable event for the same ID keeps its original profile.
    add_post(db, store, 2)
    assert claim(store, "old", additional_sources=(descriptor(new),)).sources == [descriptor(CLUB)]
    assert directory_updates(tmp_path, store.db_path) == (descriptor(new),)


def test_api_budget_does_not_displace_or_fail_the_publication(directory, tmp_path, monkeypatch):
    # Whole-second observations omit the four bytes of fractional seconds.
    monkeypatch.setattr(
        publish, "build_publication", partial(publish.build_publication, observed_at=STAMP)
    )
    db, store = directory
    add_post(db, store, 1)
    first = claim(store, "a")
    add_post(db, store, 2)
    next_batch = claim(
        store,
        "b",
        additional_sources=[descriptor(EMPTY)],
        max_payload_bytes=len(first.payload_bytes()),
    )
    assert len(next_batch.items) == 1 and next_batch.sources == [descriptor(CLUB)]
    assert len(next_batch.payload_bytes()) == len(first.payload_bytes())
    assert directory_updates(tmp_path, store.db_path) == (descriptor(EMPTY),)
    with closing(sqlite3.connect(store.db_path)) as conn, conn:
        conn.execute("update sync_batches set status='failed'")
    assert directory_updates(tmp_path, store.db_path) == (descriptor(CLUB), descriptor(EMPTY))


def test_regular_sync_carries_directory_once_across_batches(directory, tmp_path):
    db, store = directory
    for i in range(3):
        add_post(db, store, i)
    delivered = []

    def send(request):
        payload = json.loads(request.content)
        delivered.append(payload)
        return httpx.Response(
            200,
            json={
                "batchId": payload["batchId"],
                "clientRunId": payload["clientRunId"],
                "payloadDigest": hashlib.sha256(request.content).hexdigest(),
                "results": [
                    {
                        **{key: item[key] for key in ("sourceId", "canonicalUrl", "revisionHash")},
                        "status": "created",
                        "publicationId": "p",
                        "revisionId": "r",
                    }
                    for item in payload["items"]
                ],
            },
        )

    with httpx.Client(transport=httpx.MockTransport(send)) as transport:
        client = IngestionSyncClient(
            store.database, tmp_path, "https://example.org", "test", http_client=transport
        )
        summary = client.sync(
            options=SyncOptions(
                batch_size=1, additional_sources=directory_updates(tmp_path, store.db_path)
            )
        )
    assert summary["items"] == 3 and summary["failed"] == 0
    assert len(delivered) == 3
    assert sum(len(b["sources"]) for b in delivered) == 4
    assert not directory_updates(tmp_path, store.db_path)


def test_registration_requires_explicit_opt_in_and_the_right_store(directory, tmp_path, capsys):
    _, store = directory
    assert not directory_updates(tmp_path, tmp_path / "other.sqlite")
    config = tmp_path / "wechat-refresh.json"
    config.write_text('{"catalog":"ids.csv","campus":true}')
    assert not directory_updates(tmp_path, store.db_path)
    config.write_text('{"catalog":"ids.csv","publish_catalog":"some-private-value"}')
    assert not directory_updates(tmp_path, store.db_path)
    err = capsys.readouterr().err
    assert "skipping registration" in err and "some-private-value" not in err


def test_source_ceiling_preserves_the_real_source_and_defers_the_rest(directory):
    db, store = directory
    add_post(db, store, 1)
    extras = [descriptor(Account(f"MP_WXS_{2000000000 + i}", f"学院{i}")) for i in range(502)]
    batch = claim(store, "many", additional_sources=extras)
    assert len(batch.items) == 1
    assert len(batch.sources) == 500
    assert descriptor(CLUB) in batch.sources
    assert extras[498] in batch.sources and extras[499] not in batch.sources
    assert (
        claim(store, "many", additional_sources=extras[::-1]).payload_bytes()
        == batch.payload_bytes()
    )
