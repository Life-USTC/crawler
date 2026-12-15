"""An opt-in input for the existing incremental crawl, using its normal outbox."""

from __future__ import annotations

import asyncio
import csv
import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import SQLAlchemyError

from ..store import Store
from ..sync.models import PublicationSourceDescriptor
from .archive import open_archive, register, select_accounts
from .campus import import_campus
from .catalog import read_catalog
from .feeds import fetch_feeds
from .publish import descriptor, enqueue
from .sources import import_archive


class Feed(BaseModel):
    model_config = ConfigDict(extra="forbid")
    provider: str
    base_url: str
    sources: list[str] = Field(min_length=1)
    page_size: int = Field(default=20, ge=1, le=100)
    max_pages: int = Field(default=5, ge=1, le=1000)


class Inputs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    catalog: Path
    archives: list[Path] = Field(default_factory=list)
    recheck_per_account: int = Field(default=50, ge=0, le=1000, strict=True)
    campus: bool = False
    publish_catalog: bool = Field(default=False, strict=True)
    feeds: list[Feed] = Field(default_factory=list)


def directory_updates(data_dir: Path, db_path: Path) -> tuple[PublicationSourceDescriptor, ...]:
    """Compare only explicitly selected profiles against durable batch snapshots."""
    config = data_dir / "wechat-refresh.json"
    if not config.is_file() or db_path.resolve() != (data_dir / "crawler.sqlite").resolve():
        return ()
    try:
        cfg = Inputs.model_validate_json(config.read_bytes())
        if not cfg.publish_catalog:
            return ()
        catalog = read_catalog(config.parent / cfg.catalog)
        expected = {account.source_id: descriptor(account) for account in catalog}
        # The writer replays pending batches before making any fresh claims.
        # A rejected batch cannot confirm registration. Reconsider it next run.
        unseen = set(expected)
        with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            for (payload,) in db.execute(
                """SELECT sources_json FROM sync_batches
                WHERE status IN ('acked','pending','uploading')
                AND instr(sources_json, 'wechat-') ORDER BY rowid DESC"""
            ):
                for row in json.loads(payload):
                    source_id = row["id"]
                    if source_id in unseen:
                        unseen.remove(source_id)
                        if PublicationSourceDescriptor.model_validate(row) == expected[source_id]:
                            del expected[source_id]
                if not unseen:
                    break
        return tuple(expected.values())
    except (ValueError, OSError, KeyError, TypeError, csv.Error, sqlite3.Error):
        # A broken optional catalog must not block other publication sources.
        print("WeChat directory unavailable, skipping registration", file=sys.stderr)
        return ()


def refresh(data_dir: Path, config: Path) -> dict:
    """Only the operator's explicit catalog can enter the regular sync queue."""
    cfg = Inputs.model_validate_json(config.read_bytes())
    base = config.parent
    catalog = base / cfg.catalog
    selected = read_catalog(catalog)
    if not (cfg.archives or cfg.campus or cfg.feeds):
        raise ValueError("no inputs configured")
    destination = data_dir / "crawler.sqlite"
    scans = []
    with open_archive(data_dir / "wechat.sqlite") as db:
        register(db, selected, curated=True)
        for path in cfg.archives:
            try:
                batch = import_archive(
                    db,
                    base / path,
                    [],
                    mode="incremental",
                    allowed={a.mp_id for a in selected},
                    recheck=cfg.recheck_per_account,
                )
                if not batch:
                    raise ValueError("no accounts from catalog")
                scans.extend(batch)
            except (ValueError, OSError, sqlite3.Error):
                scans.append({"error": "archive_unavailable"})
        if cfg.campus:
            try:
                scans.extend(import_campus(db, destination, catalog, selected, mode="incremental"))
            except (ValueError, OSError, sqlite3.Error):
                scans.append({"error": "campus_unavailable"})
        for feed in cfg.feeds:
            try:
                accounts = select_accounts(selected, feed.sources)
                scans.extend(
                    asyncio.run(
                        fetch_feeds(
                            db,
                            accounts,
                            base=feed.base_url,
                            provider=feed.provider,
                            page_size=feed.page_size,
                            max_pages=feed.max_pages,
                            mode="incremental",
                        )
                    )
                )
            except (ValueError, OSError, sqlite3.Error):
                scans.append({"error": "feed_unavailable"})
        errors = sum(bool(scan.get("error")) for scan in scans)
        with closing(Store(destination, data_dir)) as store:
            sent = enqueue(db, store, selected)
    return {
        "scanned": sum(scan.get("scanned", 0) for scan in scans),
        "rechecked": sum(scan.get("rechecked", 0) for scan in scans),
        "deferred": sum(scan.get("deferred", 0) for scan in scans),
        "inserted": sum(scan.get("inserted", 0) for scan in scans),
        "updated": sum(scan.get("updated", 0) for scan in scans),
        "incomplete": sum(scan.get("complete") is False for scan in scans),
        "errors": errors,
        "queued": sum(row.get("scanned", 0) for row in sent),
    }


def refresh_if_configured(data_dir: Path, db_path: Path) -> dict | None:
    config = data_dir / "wechat-refresh.json"
    if not config.is_file() or db_path.resolve() != (data_dir / "crawler.sqlite").resolve():
        return None
    try:
        return refresh(data_dir, config)
    except (ValueError, OSError, KeyError, TypeError, csv.Error, sqlite3.Error, SQLAlchemyError):
        return {"errors": 1, "error": "wechat_refresh_failed"}
