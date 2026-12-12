from dataclasses import replace
from datetime import datetime
from unittest.mock import Mock, patch

import pytest
from sqlalchemy import event, select
from sqlalchemy.exc import IntegrityError

from tests.support import store_core
from ustc_crawler.db.models import Source


def test_registration_updates_changed_fields_once_and_preserves_created_at(
    make_store, make_source_config
):
    store = make_store([])
    news = make_source_config(max_images_per_page=5)
    unit = make_source_config(id="unit", name="院系")
    commits = Mock()
    event.listen(store.database.engine, "commit", commits)
    with patch("ustc_crawler.store.utc_now", return_value="2026-01-01T00:00:00Z"):
        store.add_sources(iter([news, unit]))
    commits.assert_called_once()
    changes = store_core(store).total_changes
    store.add_sources([news, unit])
    assert store_core(store).total_changes == changes

    store.add_source(replace(news, max_images_per_page=None, aliases=["科大新闻"]))
    assert store_core(store).total_changes == changes + 1
    with store.database.session_factory() as session:
        row = session.get(Source, news.id)
        assert row.created_at == "2026-01-01T00:00:00Z"
        assert row.aliases == '["科大新闻"]'
        assert row.max_images_per_page is None


def test_source_registration_rolls_back_the_whole_configuration(make_store, make_source_config):
    store = make_store([])
    with pytest.raises(IntegrityError):
        store.add_sources([make_source_config(), make_source_config(id="broken", name=None)])
    with store.database.session_factory() as session:
        assert list(session.scalars(select(Source.id))) == []


def test_seed_freshness_is_batched_and_scoped_to_current_ownership(make_store, make_source_config):
    store = make_store([make_source_config(), make_source_config(id="unit")])
    owners = {f"https://news.example.test/{index}": "news" for index in range(501)}
    moved = "https://unit.example.test/"
    owners[moved] = "unit"
    for url, timestamp in (
        ("https://news.example.test/0", "2026-01-02T00:00:00+08:00"),
        ("https://news.example.test/500", "2026-01-01T20:00:00Z"),
        (moved, "2026-01-03T00:00:00Z"),
    ):
        store.enqueue(url, "news")
        with patch("ustc_crawler.store.utc_now", return_value=timestamp):
            store.mark_done(url, "HTTP 503")

    queries = Mock()
    event.listen(store.database.engine, "before_cursor_execute", queries)
    assert store.last_seed_attempts({}) == {}
    queries.assert_not_called()
    latest = datetime.fromisoformat("2026-01-01T20:00:00Z")
    assert store.last_seed_attempts(owners) == {"news": int(latest.timestamp()), "unit": 0}
    assert queries.call_count == 2
    assert store.last_seed_attempt("unit", [moved]) == 0
    assert store.last_seed_attempt("news", []) == 0
