from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import signal
import sys
from collections.abc import Iterator
from pathlib import Path

from .crawl import CrawlOptions, run_crawl
from .db import create_database, upgrade_database
from .discover import discover_units
from .media import MediaOptions, download_saved_images
from .store import Store
from .sync import (
    DEFAULT_BATCH_CONCURRENCY,
    DEFAULT_OBJECT_CONCURRENCY,
    MAX_BATCH_CONCURRENCY,
    MAX_OBJECT_CONCURRENCY,
    MAX_PUBLICATION_BATCH_ITEMS,
    IngestionOutbox,
    IngestionSyncClient,
    SyncOptions,
    ingestion_secret_from_environment,
    sync_backfill,
)
from .web import serve_dashboard


def _path(value: str) -> str:
    return str(Path(value))


@contextlib.contextmanager
def _sigterm_as_keyboard_interrupt() -> Iterator[None]:
    """Translate SIGTERM into KeyboardInterrupt so loops can shut down cleanly.

    Signal handlers only run in the main thread; outside it the wrapper is a
    no-op.  The previous disposition is always restored.
    """

    def _interrupt(_signum: int, _frame: object) -> None:
        raise KeyboardInterrupt

    try:
        previous = signal.signal(signal.SIGTERM, _interrupt)
    except ValueError:
        yield
        return
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)


def _sync_connection_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--server",
        default=os.environ.get("USTC_CRAWLER_SERVER", ""),
        help="server origin for publication ingestion",
    )


def _sync_storage_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--db", default="data/crawler.sqlite", type=_path)
    parser.add_argument("--data-dir", default="data", type=_path)


def _large_attachment_guard_arg(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--defer-new-large-attachments",
        action="store_true",
        default=os.environ.get("USTC_CRAWLER_DEFER_NEW_LARGE_ATTACHMENTS") == "1",
        help="defer new attachments larger than 32 MiB (USTC_CRAWLER_DEFER_NEW_LARGE_ATTACHMENTS=1)",
    )


def _iso_date(value: str) -> str:
    from datetime import datetime

    if value == "":
        return value
    try:
        datetime.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"--since must be YYYY-MM-DD: {value}") from exc
    return value


def _source_image_caps(config_path: str) -> dict[str, int]:
    from .config import load_config

    sources, _ = load_config(config_path, include_supplemental=True)
    return {
        source.id: source.max_images_per_page
        for source in sources
        if source.max_images_per_page is not None and source.max_images_per_page > 0
    }


def _failure_exit_code(result: dict) -> int:
    """Exit code 2 when a command reports errors or unfinished delivery."""

    failed = int(result.get("failed", 0) or 0)
    errors = int(result.get("errors", 0) or 0)
    failed_events = int(result.get("failed_events", 0) or 0)
    pending = int(result.get("pending", 0) or 0)
    return (
        2
        if failed or errors or failed_events or pending or result.get("status") == "partial"
        else 0
    )


@contextlib.contextmanager
def _sync_instance_lock(data_dir: str) -> Iterator[bool]:
    """Non-blocking single-instance lock for sync runs.

    Yields False when another sync process already holds
    ``<data_dir>/sync.lock``; otherwise yields True and holds the lock
    until the context exits.  The OS releases the lock at process exit,
    even on a crash, so a killed run never wedges later rounds.
    """

    lock_path = Path(data_dir) / "sync.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a") as handle:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ustc-crawler", description="Crawl public USTC news and unit sites locally"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    discover = sub.add_parser(
        "discover-ustc", help="discover colleges/departments from the official directory"
    )
    discover.add_argument("--directory-url", default="https://www.ustc.edu.cn/yxjs.htm")
    discover.add_argument("--output", default="data/discovered_units.json", type=_path)

    crawl = sub.add_parser("crawl", help="crawl configured sources; rerun to resume")
    crawl.add_argument("--config", default="config/sources.yaml", type=_path)
    crawl.add_argument("--db", default="data/crawler.sqlite", type=_path)
    crawl.add_argument("--data-dir", default="data", type=_path)
    crawl.add_argument(
        "--failure-report", default=None, type=_path, help="write a bounded source failure report"
    )
    crawl.add_argument("--units", default="data/discovered_units.json", type=_path)
    crawl.add_argument("--include-units", action="store_true")
    crawl.add_argument(
        "--include-supplemental",
        action="store_true",
        help="include audited subdomain candidates outside the official directory",
    )
    crawl.add_argument(
        "--source",
        action="append",
        default=[],
        help="limit crawl to one or more source IDs (repeatable); default is all sources",
    )
    crawl.add_argument(
        "--secondary-sources",
        type=int,
        default=0,
        metavar="N",
        help="incrementally crawl at most N due unit or supplemental sources",
    )
    crawl.add_argument("--max-pages", type=int, default=0, help="0 means unlimited")
    crawl.add_argument("--max-pages-per-source", type=int, default=0, help="0 means unlimited")
    crawl.add_argument("--max-depth", type=int, default=0, help="0 means unlimited")
    crawl.add_argument("--concurrency", type=int, default=2)
    crawl.add_argument(
        "--delay", type=float, default=1.0, help="minimum seconds between requests to one host"
    )
    crawl.add_argument(
        "--min-value-score",
        type=int,
        default=16,
        help="index/follow article content at or above this score; low-score pages remain in the audit trail",
    )
    crawl.add_argument(
        "--no-news-first",
        action="store_true",
        help="disable publication/news priority ordering (normally news is crawled first)",
    )
    crawl.add_argument(
        "--since",
        type=_iso_date,
        default="",
        help="skip articles and undiscovered pages whose publication date is earlier than YYYY-MM-DD",
    )
    crawl.add_argument(
        "--incremental",
        action="store_true",
        help="refresh shallow listings, recover unseen current links, and avoid replaying older archives",
    )
    _large_attachment_guard_arg(crawl)

    stats = sub.add_parser("stats", help="show local crawl counts")
    stats.add_argument("--db", default="data/crawler.sqlite", type=_path)
    stats.add_argument("--data-dir", default="data", type=_path)

    export = sub.add_parser("export", help="export articles as UTF-8 JSONL")
    export.add_argument("--db", default="data/crawler.sqlite", type=_path)
    export.add_argument("--data-dir", default="data", type=_path)
    export.add_argument("--output", default="data/exports/articles.jsonl", type=_path)

    reindex = sub.add_parser("reindex", help="re-extract saved pages without network requests")
    reindex.add_argument("--db", default="data/crawler.sqlite", type=_path)
    reindex.add_argument("--data-dir", default="data", type=_path)
    reindex.add_argument(
        "--source",
        action="append",
        default=[],
        help="limit re-extraction to one or more source IDs (repeatable)",
    )
    reindex.add_argument(
        "--after-url",
        default="",
        help="resume after this saved page URL (keyset cursor)",
    )
    reindex.add_argument(
        "--limit",
        type=int,
        default=0,
        help="maximum saved pages to re-extract (0 means all)",
    )

    rebuild_markdown = sub.add_parser(
        "rebuild-markdown",
        help="rebuild article Markdown from saved body HTML without network requests",
    )
    _sync_storage_args(rebuild_markdown)
    rebuild_markdown.add_argument(
        "--source",
        action="append",
        default=[],
        help="limit the repair to one or more source IDs (repeatable)",
    )
    rebuild_markdown.add_argument(
        "--after-url",
        default="",
        help="resume after this article URL (keyset cursor)",
    )
    rebuild_markdown.add_argument(
        "--limit",
        type=int,
        default=0,
        help="maximum articles to rebuild (0 means all)",
    )

    retext = sub.add_parser(
        "retext",
        help="recompute article body_text from stored body_html without network requests",
    )
    retext.add_argument("--db", default="data/crawler.sqlite", type=_path)
    retext.add_argument("--data-dir", default="data", type=_path)
    retext.add_argument(
        "--source",
        action="append",
        default=[],
        help="limit recomputation to one or more source IDs (repeatable)",
    )

    rebuild_bundles = sub.add_parser(
        "rebuild-bundles", help="rebuild URL-specific article JSON/HTML archives"
    )
    rebuild_bundles.add_argument("--db", default="data/crawler.sqlite", type=_path)
    rebuild_bundles.add_argument("--data-dir", default="data", type=_path)

    score = sub.add_parser(
        "score-pages",
        help="quickly rescore the saved page inventory without reparsing HTML or making requests",
    )
    score.add_argument("--db", default="data/crawler.sqlite", type=_path)
    score.add_argument("--data-dir", default="data", type=_path)

    assets = sub.add_parser(
        "backfill-assets",
        help="copy legacy document responses already stored under pages into data/assets",
    )
    assets.add_argument("--db", default="data/crawler.sqlite", type=_path)
    assets.add_argument("--data-dir", default="data", type=_path)

    report = sub.add_parser("report", help="summarize publication activity per source")
    report.add_argument("--db", default="data/crawler.sqlite", type=_path)
    report.add_argument("--data-dir", default="data", type=_path)
    report.add_argument("--output", default="data/exports/source-report.json", type=_path)

    attachment_storage = sub.add_parser(
        "report-attachment-storage",
        help="measure local public document originals larger than 32 MiB",
    )
    _sync_storage_args(attachment_storage)
    attachment_storage.add_argument(
        "--limit", type=int, default=25, help="maximum largest objects and skipped examples to show"
    )

    cleanup = sub.add_parser(
        "cleanup-data",
        help="remove misclassified blocked-host articles and orphan media (dry-run by default)",
    )
    cleanup.add_argument("--config", default="config/sources.yaml", type=_path)
    cleanup.add_argument("--db", default="data/crawler.sqlite", type=_path)
    cleanup.add_argument("--data-dir", default="data", type=_path)
    cleanup.add_argument(
        "--source",
        default="",
        help="limit blocked-host cleanup to one source (default: all sources)",
    )
    cleanup.add_argument(
        "--commit",
        action="store_true",
        help="actually delete rows; without this flag only counts are reported",
    )

    media = sub.add_parser(
        "download-images", help="download all images referenced by locally saved articles"
    )
    media.add_argument("--db", default="data/crawler.sqlite", type=_path)
    media.add_argument("--data-dir", default="data", type=_path)
    media.add_argument("--concurrency", type=int, default=16)
    media.add_argument(
        "--delay", type=float, default=0.5, help="minimum seconds between requests to one host"
    )
    media.add_argument("--max-image-bytes", type=int, default=20 * 1024 * 1024)
    media.add_argument(
        "--source",
        action="append",
        default=[],
        help="limit media downloads to one or more source IDs (repeatable)",
    )

    serve = sub.add_parser("serve", help="serve a read-only local crawl dashboard")
    serve.add_argument("--db", default="data/crawler.sqlite", type=_path)
    serve.add_argument("--data-dir", default="data", type=_path)
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", default=8765, type=int)

    db_upgrade = sub.add_parser(
        "db-upgrade",
        help="apply pending Alembic migrations to an existing local database",
    )
    db_upgrade.add_argument("--db", default="data/crawler.sqlite", type=_path)

    sync = sub.add_parser(
        "sync",
        help=(
            "upload persisted publication batches using the machine ingestion secret "
            "(USTC_CRAWLER_INGESTION_SECRET); exits 2 when any batch failed"
        ),
        description=(
            "Upload persisted publication batches. Set "
            "USTC_CRAWLER_INGESTION_SECRET in the process environment; "
            "the secret is never accepted as a command-line argument. "
            "Exit code is 2 when the summary reports failed batches, so "
            "wrappers must treat 2 (like 124 from timeout) as a non-crash "
            "stop."
        ),
    )
    _sync_connection_args(sync)
    _sync_storage_args(sync)
    _large_attachment_guard_arg(sync)
    sync.add_argument(
        "--prewarm-images",
        type=int,
        default=os.environ.get("USTC_CRAWLER_PREWARM_IMAGES", "0"),
        help="maximum recent publication images to archive after batch sync (0 disables)",
    )
    images = sub.add_parser("archive-images", help="prewarm the publication image archive")
    _sync_connection_args(images)
    _sync_storage_args(images)
    images.add_argument("--limit", type=int, default=60)
    images.add_argument("--source", help="select one local crawler source")
    archive_selection = images.add_mutually_exclusive_group()
    archive_selection.add_argument(
        "--inventory", action="store_true", help="scan current public production images"
    )
    archive_selection.add_argument(
        "--retry-only", action="store_true", help="retry due transient archive failures"
    )
    images.add_argument(
        "--inventory-page-size",
        type=int,
        help="entries to inspect per inventory page (1–60), independently of the work limit",
    )
    images.add_argument(
        "--inventory-through",
        help="scan through this image hash with a separate resumable checkpoint",
    )
    images.add_argument(
        "--fetch-missing", action="store_true", help="allow origin fetches for missing local files"
    )
    images.add_argument("--dry-run", action="store_true")
    images.add_argument("--restart", action="store_true", help="start the inventory scan again")
    images.add_argument("--origin-interval", type=float, default=1)
    images.add_argument(
        "--overlap-origins",
        action="store_true",
        help="overlap distinct origin hosts in inventory backfill",
    )
    images.add_argument(
        "--origin-concurrency",
        type=int,
        help="maximum concurrent origin hosts with --overlap-origins (2–3, default 2)",
    )
    images.add_argument(
        "--origin-global-interval",
        type=float,
        help="start interval across origin hosts (minimum 1s, or 0.85s with at least 2s per host)",
    )
    sync.add_argument(
        "--batch-size",
        type=int,
        default=50,
        metavar="N",
        help=f"items per ingestion request (default: 50, max: {MAX_PUBLICATION_BATCH_ITEMS})",
    )
    sync.add_argument("--max-payload-bytes", type=int, default=2 * 1024 * 1024)
    sync.add_argument(
        "--archive-db",
        default=None,
        type=_path,
        help="separate archive database used to recover objects for a repair outbox",
    )
    sync.add_argument(
        "--missing-only",
        action="store_true",
        help=(
            "create only publications missing on the server; for a separate repair database, "
            "never the live outbox"
        ),
    )
    sync.add_argument("--max-batches", type=int, default=0, help="0 means all pending batches")
    sync.add_argument("--max-retries", type=int, default=3)
    sync.add_argument(
        "--object-concurrency",
        type=int,
        default=DEFAULT_OBJECT_CONCURRENCY,
        metavar="N",
        help=(
            "maximum concurrent object uploads across all batches "
            f"(default: {DEFAULT_OBJECT_CONCURRENCY}, max: {MAX_OBJECT_CONCURRENCY})"
        ),
    )
    sync.add_argument(
        "--batch-concurrency",
        type=int,
        default=DEFAULT_BATCH_CONCURRENCY,
        metavar="N",
        help=(
            "maximum ingestion batches delivered concurrently "
            f"(default: {DEFAULT_BATCH_CONCURRENCY}, max: {MAX_BATCH_CONCURRENCY})"
        ),
    )

    sync_backfill_command = sub.add_parser(
        "sync-backfill",
        help="enqueue existing articles for later sync without making network requests",
    )
    _sync_storage_args(sync_backfill_command)
    sync_backfill_command.add_argument(
        "--outbox-db",
        default=None,
        type=_path,
        help="write repair events to a separate outbox database instead of the archive database",
    )
    sync_backfill_command.add_argument("--chunk-size", type=int, default=100)
    sync_backfill_command.add_argument(
        "--source",
        action="append",
        default=[],
        help="limit backfill to one or more source IDs (repeatable)",
    )
    sync_backfill_command.add_argument(
        "--after-url",
        default="",
        help="resume after this article URL (keyset cursor)",
    )
    sync_backfill_command.add_argument(
        "--limit",
        type=int,
        default=0,
        help="maximum articles to enqueue (0 means all matching articles)",
    )

    requeue = sub.add_parser(
        "sync-requeue-failed",
        help=(
            "release events from batches that failed for local reasons "
            "(default: immutable_object_changed) back to the pending outbox"
        ),
    )
    _sync_storage_args(requeue)
    requeue.add_argument(
        "--error",
        action="append",
        default=[],
        help="last_error code to requeue (repeatable; default: immutable_object_changed)",
    )
    requeue.add_argument(
        "--force",
        action="store_true",
        help="also requeue batches that already exhausted the attempt threshold",
    )

    recover = sub.add_parser(
        "sync-recover-oversized",
        help="release events from one oversized in-flight batch back to the pending outbox",
    )
    _sync_storage_args(recover)
    recover.add_argument(
        "batch_id",
        help="id of the oversized batch to supersede and release",
    )
    from .wechat.cli import add_parser

    add_parser(sub)
    return parser


def _ingestion_server(parser: argparse.ArgumentParser, args: argparse.Namespace) -> str:
    if not args.server:
        parser.error("--server is required for ingestion commands")
    return args.server


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "report-attachment-storage":
        from .sync.attachment_storage import attachment_storage_report

        if args.limit < 0:
            parser.error("--limit must be nonnegative")
        summary = attachment_storage_report(Path(args.db), Path(args.data_dir), limit=args.limit)
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0
    if args.command == "wechat":
        from .wechat.cli import run

        if args.action in {"status", "serve", "reconcile"}:
            return run(args)
        with _sync_instance_lock(str(args.data_dir)) as acquired:
            if not acquired:
                print(json.dumps({"status": "skipped", "reason": "lock_busy"}))
                return 0
            with _sigterm_as_keyboard_interrupt():
                return run(args)
    if args.command == "archive-images":
        from .sync.image_archive import print_archive_result, run_archive_command

        if args.source and args.inventory:
            parser.error("--source is for local runs")
        with _sync_instance_lock(args.data_dir) as acquired:
            if not acquired:
                print_archive_result({"status": "skipped", "reason": "sync_already_running"})
                return 0
            result = run_archive_command(
                server=_ingestion_server(parser, args),
                secret=ingestion_secret_from_environment(),
                db=args.db,
                data_dir=args.data_dir,
                limit=args.limit,
                source=args.source,
                inventory=args.inventory,
                retry_only=args.retry_only,
                inventory_page_size=args.inventory_page_size,
                inventory_through=args.inventory_through,
                fetch_missing=args.fetch_missing,
                dry_run=args.dry_run,
                restart=args.restart,
                origin_interval=args.origin_interval,
                overlap_origins=args.overlap_origins,
                origin_global_interval=args.origin_global_interval,
                origin_concurrency=args.origin_concurrency,
            )
            print_archive_result(result)
            return 2 if result["status"] == "failed" or result.get("retry") else 0
    if args.command == "sync":
        server = _ingestion_server(parser, args)
        secret = ingestion_secret_from_environment()
        if args.prewarm_images < 0:
            parser.error("--prewarm-images cannot be negative")
        with _sync_instance_lock(args.data_dir) as acquired:
            if not acquired:
                # Timer semantics: another sync instance is running, so skip
                # this round cleanly and let the next invocation retry.
                print(
                    f"sync already running for data dir {args.data_dir} "
                    f"({Path(args.data_dir) / 'sync.lock'} held); skipping this run",
                    file=sys.stderr,
                )
                print(
                    json.dumps(
                        {
                            "status": "skipped",
                            "health": "degraded",
                            "reason": "sync_already_running",
                        },
                        sort_keys=True,
                    )
                )
                return 0
            store = Store(args.db, args.data_dir)
            archive_store = None
            try:
                from .wechat.refresh import directory_updates

                archive_store = Store(args.archive_db, args.data_dir) if args.archive_db else None
                client = IngestionSyncClient(
                    store.database,
                    args.data_dir,
                    server,
                    secret,
                    archive_database=archive_store.database if archive_store else None,
                )
                try:
                    summary = client.sync(
                        options=SyncOptions(
                            batch_size=args.batch_size,
                            max_payload_bytes=args.max_payload_bytes,
                            max_batches=args.max_batches,
                            max_retries=args.max_retries,
                            object_concurrency=args.object_concurrency,
                            batch_concurrency=args.batch_concurrency,
                            missing_only=args.missing_only,
                            defer_new_large_attachments=args.defer_new_large_attachments,
                            additional_sources=()
                            if args.missing_only
                            else directory_updates(Path(args.data_dir), Path(args.db)),
                        )
                    )
                finally:
                    client.close()
                result = dict(summary)
                if args.prewarm_images and not args.missing_only:
                    from .sync.image_archive import run_archive_command

                    result["image_archive"] = run_archive_command(
                        server=server,
                        secret=secret,
                        db=args.archive_db or args.db,
                        data_dir=args.data_dir,
                        limit=args.prewarm_images,
                        recent=True,
                        fetch_missing=True,
                    )
                print(json.dumps(result, ensure_ascii=False, indent=2))
            finally:
                store.close()
                if archive_store is not None:
                    archive_store.close()
        return _failure_exit_code(summary)
    if args.command == "sync-backfill":
        store = Store(args.db, args.data_dir)
        outbox_database = None
        try:
            outbox_database = create_database(args.outbox_db) if args.outbox_db else None
            print(
                json.dumps(
                    sync_backfill(
                        store,
                        outbox=IngestionOutbox(outbox_database) if outbox_database else None,
                        chunk_size=args.chunk_size,
                        source_ids=set(args.source) or None,
                        after_url=args.after_url,
                        limit=args.limit,
                    ),
                    ensure_ascii=False,
                    indent=2,
                )
            )
        finally:
            store.close()
            if outbox_database is not None:
                outbox_database.close()
        return 0
    if args.command == "sync-requeue-failed":
        store = Store(args.db, args.data_dir)
        try:
            outbox = IngestionOutbox(store.database)
            print(
                json.dumps(
                    outbox.requeue_failed_batches(
                        errors=set(args.error) or {"immutable_object_changed"},
                        force=args.force,
                    ),
                    ensure_ascii=False,
                    indent=2,
                )
            )
        finally:
            store.close()
        return 0
    if args.command == "sync-recover-oversized":
        store = Store(args.db, args.data_dir)
        try:
            outbox = IngestionOutbox(store.database)
            released = outbox.recover_oversized_batch(args.batch_id)
            print(
                json.dumps(
                    {"batch": args.batch_id, "events": released},
                    ensure_ascii=False,
                    indent=2,
                )
            )
        finally:
            store.close()
        return 0
    if args.command == "discover-ustc":
        result = discover_units(args.directory_url, args.output)
        print(
            json.dumps(
                {
                    "units": len(result.get("units", [])),
                    "excluded": len(result.get("excluded", [])),
                    "error": result.get("error", ""),
                },
                ensure_ascii=False,
            )
        )
        return 0 if not result.get("error") else 1
    if args.command == "db-upgrade":
        upgrade_database(args.db)
        print(json.dumps({"database": args.db, "status": "upgraded"}, ensure_ascii=False))
        return 0
    if args.command == "crawl":
        if args.secondary_sources < 0:
            parser.error("--secondary-sources must be nonnegative")
        if args.secondary_sources and (not args.incremental or args.source):
            parser.error("--secondary-sources requires --incremental and excludes --source")
        options = CrawlOptions(
            config_path=args.config,
            db_path=args.db,
            data_dir=args.data_dir,
            units_path=args.units,
            include_units=args.include_units,
            include_supplemental=args.include_supplemental,
            max_pages=args.max_pages,
            max_pages_per_source=args.max_pages_per_source,
            max_depth=args.max_depth,
            concurrency=args.concurrency,
            delay=args.delay,
            min_value_score=args.min_value_score,
            news_first=not args.no_news_first,
            since=args.since,
            incremental=args.incremental,
            source_ids=args.source,
            failure_report=args.failure_report or "",
            secondary_sources=args.secondary_sources,
            defer_new_large_attachments=args.defer_new_large_attachments,
        )
        try:
            with _sigterm_as_keyboard_interrupt():
                result = run_crawl(options)
                if args.incremental and not args.source and not args.secondary_sources:
                    from .wechat.refresh import refresh_if_configured

                    directory = Path(args.data_dir)
                    if (directory / "wechat-refresh.json").is_file():
                        with _sync_instance_lock(args.data_dir) as acquired:
                            update = (
                                refresh_if_configured(directory, Path(args.db))
                                if acquired
                                else {"status": "skipped", "reason": "lock_busy"}
                            )
                        if update is not None:
                            result["wechat"] = update
                            if update.get("errors"):
                                result["errors"] = result.get("errors", 0) + update["errors"]
        except KeyboardInterrupt:
            print("crawl interrupted by SIGTERM; shutting down", file=sys.stderr)
            return 130
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return _failure_exit_code(result)
    if args.command == "stats":
        store = Store(args.db, args.data_dir)
        try:
            print(json.dumps(store.stats(), ensure_ascii=False, indent=2))
        finally:
            store.close()
        return 0
    if args.command == "export":
        store = Store(args.db, args.data_dir)
        try:
            print(store.export_jsonl(args.output))
        finally:
            store.close()
        return 0
    if args.command == "reindex":
        store = Store(args.db, args.data_dir)
        try:
            result = store.reindex_extractions(
                set(args.source) or None,
                after_url=args.after_url,
                limit=args.limit,
            )
            print(
                json.dumps(
                    result,
                    ensure_ascii=False,
                    indent=2,
                )
            )
        finally:
            store.close()
        return _failure_exit_code(result)
    if args.command == "rebuild-markdown":
        store = Store(args.db, args.data_dir)
        try:
            with _sigterm_as_keyboard_interrupt():
                result = store.rebuild_markdown(
                    set(args.source) or None,
                    after_url=args.after_url,
                    limit=args.limit,
                    progress=lambda result: print(
                        "Markdown rebuild: " + json.dumps(result, ensure_ascii=False),
                        file=sys.stderr,
                        flush=True,
                    ),
                )
            print(
                json.dumps(
                    result,
                    ensure_ascii=False,
                    indent=2,
                )
            )
        except KeyboardInterrupt:
            print("Markdown rebuild interrupted; completed articles are saved.", file=sys.stderr)
            return 130
        finally:
            store.close()
        return _failure_exit_code(result)
    if args.command == "retext":
        store = Store(args.db, args.data_dir)
        try:
            result = store.retext_article_bodies(set(args.source) or None)
            print(
                json.dumps(
                    result,
                    ensure_ascii=False,
                    indent=2,
                )
            )
        finally:
            store.close()
        return _failure_exit_code(result)
    if args.command == "rebuild-bundles":
        store = Store(args.db, args.data_dir)
        try:
            print(json.dumps(store.rebuild_article_bundles(), ensure_ascii=False, indent=2))
        finally:
            store.close()
        return 0
    if args.command == "score-pages":
        store = Store(args.db, args.data_dir)
        try:
            print(json.dumps(store.rescore_pages(), ensure_ascii=False, indent=2))
        finally:
            store.close()
        return 0
    if args.command == "backfill-assets":
        store = Store(args.db, args.data_dir)
        try:
            print(json.dumps(store.backfill_assets_from_pages(), ensure_ascii=False, indent=2))
        finally:
            store.close()
        return 0
    if args.command == "report":
        store = Store(args.db, args.data_dir)
        try:
            report = store.source_report(args.output)
            print(
                json.dumps(
                    {"sources": len(report), "output": args.output}, ensure_ascii=False, indent=2
                )
            )
        finally:
            store.close()
        return 0
    if args.command == "cleanup-data":
        source_caps = _source_image_caps(args.config)
        store = Store(args.db, args.data_dir)
        try:
            result = store.cleanup_data(
                source_id=args.source or None,
                commit=args.commit,
                source_caps=source_caps,
            )
            print(json.dumps(result, ensure_ascii=False, indent=2))
        finally:
            store.close()
        return 0
    if args.command == "download-images":
        result = download_saved_images(
            MediaOptions(
                db_path=args.db,
                data_dir=args.data_dir,
                concurrency=args.concurrency,
                delay=args.delay,
                max_image_bytes=args.max_image_bytes,
                source_ids=tuple(args.source),
            )
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    if args.command == "serve":
        return serve_dashboard(args.db, args.data_dir, args.host, args.port)
    return 2
