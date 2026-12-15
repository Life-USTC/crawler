"""Commands for a WeChat archive and its handoff to the existing crawler outbox."""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import sqlite3
import sys
import xml.etree.ElementTree as ET
from contextlib import closing
from pathlib import Path

from sqlalchemy.exc import SQLAlchemyError

from ..store import Store
from .archive import accounts_in, inventory, open_archive, register
from .catalog import read_catalog
from .feeds import PROVIDERS, fetch_feeds
from .publish import enqueue, reconcile
from .sources import import_archive


def add_parser(commands: argparse._SubParsersAction) -> None:
    wechat = commands.add_parser("wechat", help="archive WeChat accounts and queue publications")
    actions = wechat.add_subparsers(dest="action", required=True)
    for action, help_text in (
        ("register", "load account IDs, names and aliases from a CSV file"),
        ("import", "read a local SQLite archive without modifying the input"),
        ("load", "load public HTML, CSV or RSS exported for one account"),
        ("campus", "match original links and dated reprints in an existing public crawl"),
        ("refresh", "read configured incremental inputs and update the regular outbox"),
        ("fetch", "read an account feed from an authorized RSS service"),
        ("status", "report account coverage and scan results"),
        ("reconcile", "check current publication and withdrawal receipts in a read-only outbox"),
        ("enqueue", "stage available posts and later withdrawals in the regular sync outbox"),
        ("serve", "browse the local archive and per-account RSS on loopback"),
    ):
        cmd = actions.add_parser(action, help=help_text)
        cmd.add_argument("--data-dir", type=Path, default=Path("data"))
        if action not in ("register", "serve", "refresh"):
            cmd.add_argument(
                "--source",
                action="append",
                default=[],
                help="stable ID, name or alias (repeatable)",
            )
        if action in ("register", "import", "campus", "load"):
            cmd.add_argument("--input", type=Path, required=True)
        if action in ("import", "fetch", "campus"):
            cmd.add_argument("--mode", choices=("incremental", "backfill"), required=True)
            cmd.add_argument("--restart", action="store_true", help="rescan from the beginning")
        if action in ("import", "enqueue", "campus"):
            cmd.add_argument("--limit", type=int, default=0, help="per-account limit (0 for all)")
        if action == "import":
            cmd.add_argument(
                "--recheck",
                type=int,
                default=0,
                help="also revisit N We-MP-RSS rows per account in incremental mode (0–1000)",
            )
        if action == "fetch":
            cmd.add_argument("--base-url", required=True)
            cmd.add_argument("--provider", choices=PROVIDERS, required=True)
            cmd.add_argument("--page-size", type=int, default=20)
            cmd.add_argument(
                "--max-pages", type=int, default=5, help="pages per account per invocation"
            )
        if action in ("enqueue", "reconcile"):
            cmd.add_argument(
                "--db", type=Path, help="crawler outbox (default: DATA_DIR/crawler.sqlite)"
            )
        if action == "enqueue":
            cmd.add_argument(
                "--replay", action="store_true", help="reconcile against a rebuilt outbox"
            )
        if action == "campus":
            cmd.add_argument(
                "--db", type=Path, help="public crawl (default: DATA_DIR/crawler.sqlite)"
            )
        if action == "refresh":
            cmd.add_argument("--config", type=Path, help="default: DATA_DIR/wechat-refresh.json")
        if action == "serve":
            cmd.add_argument("--port", type=int, default=8766)


def run(args: argparse.Namespace) -> int:
    archive = args.data_dir / "wechat.sqlite"
    try:
        if args.action == "refresh":
            from .refresh import refresh

            report = refresh(args.data_dir, args.config or args.data_dir / "wechat-refresh.json")
            print(json.dumps(report))
            return 2 if report["errors"] else 0
        if args.action == "serve":
            from .desk import serve

            serve(archive, args.port)
            return 0
        if args.action == "import" and args.input.resolve() == archive.resolve():
            raise ValueError("input must differ from the archive")
        with open_archive(archive, read_only=args.action in ("status", "reconcile")) as db:
            if args.action == "register":
                accounts = read_catalog(args.input)
                register(db, accounts, curated=True)
                result = [{"registered": len(accounts)}]
            elif args.action == "import":
                result = import_archive(
                    db,
                    args.input,
                    args.source,
                    mode=args.mode,
                    limit=args.limit,
                    restart=args.restart,
                    recheck=args.recheck,
                )
            else:
                selected = accounts_in(db, args.source)
                if args.action == "load":
                    from .feeds import LIMIT_BYTES
                    from .files import import_file

                    if len(selected) != 1 or not args.source:
                        raise ValueError("select exactly one account")
                    with args.input.open("rb") as stream:
                        data = stream.read(LIMIT_BYTES + 1)
                    result = [
                        import_file(
                            db,
                            selected[0],
                            data,
                            args.input.suffix.lower().removeprefix("."),
                            filename=args.input.name,
                        )
                    ]
                elif args.action == "reconcile":
                    result = reconcile(db, args.db or args.data_dir / "crawler.sqlite", selected)
                elif args.action == "campus":
                    from .campus import import_campus

                    result = import_campus(
                        db,
                        args.db or args.data_dir / "crawler.sqlite",
                        args.input,
                        selected,
                        mode=args.mode,
                        limit=args.limit,
                        restart=args.restart,
                    )
                elif args.action == "fetch":
                    if not selected:
                        raise ValueError("empty registry")
                    result = asyncio.run(
                        fetch_feeds(
                            db,
                            selected,
                            base=args.base_url,
                            provider=args.provider,
                            mode=args.mode,
                            page_size=args.page_size,
                            max_pages=args.max_pages,
                            restart=args.restart,
                        )
                    )
                elif args.action == "enqueue":
                    destination = args.db or args.data_dir / "crawler.sqlite"
                    if destination.resolve() == archive.resolve():
                        raise ValueError("archive and outbox must differ")
                    with closing(Store(destination, args.data_dir)) as store:
                        result = enqueue(db, store, selected, limit=args.limit, replay=args.replay)
                else:
                    result = inventory(db, selected)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        if args.action == "reconcile" and any(not row["complete"] for row in result):
            return 2
        return 2 if any(item.get("error") for item in result) else 0
    except (
        ValueError,
        KeyError,
        TypeError,
        OSError,
        csv.Error,
        ET.ParseError,
        sqlite3.Error,
        SQLAlchemyError,
    ) as exc:
        # Exception messages from remote input and database drivers can contain
        # raw rows, file names, or signed links. Keep diagnostics structural.
        print(
            json.dumps({"status": "failed", "action": args.action, "error": type(exc).__name__}),
            file=sys.stderr,
        )
        return 2
