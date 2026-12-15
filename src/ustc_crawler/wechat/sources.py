"""Read-only imports from archived WeChat MP, WeWe RSS and We-MP-RSS SQLite databases."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections import Counter
from collections.abc import Iterator
from contextlib import closing
from dataclasses import dataclass
from html import escape
from itertools import batched
from pathlib import Path

from bs4 import BeautifulSoup

from .archive import accounts_in, checkpoint, progress, register, save_post
from .records import (
    Account,
    Post,
    article_url,
    clean_body,
    from_biz,
    image_url,
    plain,
    rss_item_id,
    text,
    timestamp,
)


@dataclass(frozen=True)
class Layout:
    provider: str
    accounts: dict[str, Account]
    owner: str
    key: str
    stamp: str
    columns: str


def layout(db: sqlite3.Connection) -> Layout:
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    columns = {row[1] for row in db.execute("PRAGMA table_info(articles)")}
    if "source_accounts" in tables and {"fakeid", "article_key", "last_seen_at"} <= columns:
        accounts = {
            key: Account(from_biz(key), text(name))
            for key, name in db.execute(
                "SELECT csv_fakeid,name FROM source_accounts ORDER BY csv_fakeid"
            )
        }
        return Layout(
            "wechatmp",
            accounts,
            "fakeid",
            "article_key",
            "last_seen_at",
            "title,link,digest,cover,author_name,update_time,create_time,sent_time,raw_json",
        )
    if {"feeds", "articles"} <= tables and {
        "mp_id",
        "publish_time",
        "id",
        "pic_url",
        "title",
    } <= columns:
        accounts = {
            key: Account(key, text(name))
            for key, name in db.execute("SELECT id,mp_name FROM feeds ORDER BY id")
            # We-MP-RSS includes MP_WXS_FEATURED_ARTICLES, an aggregate
            # of manually selected articles from unrelated publishers.
            if isinstance(key, str) and re.fullmatch(r"MP_WXS_[1-9][0-9]{4,18}", key)
        }
        fields = [
            name if name in columns else f"NULL AS {name}"
            for name in (
                "url",
                "description",
                "content_html",
                "content",
                "status",
                "updated_at_millis",
            )
        ]
        provider = "we-mp-rss" if "url" in columns else "wewe-rss"
        stamps = [
            field
            for field in ("updated_at_millis", "updated_at", "created_at", "publish_time")
            if field in columns
        ]
        # Prisma SQLite dates can be epoch milliseconds, SQL timestamps or NULL.
        # Always compare like units, including rows without an update timestamp.
        values = [f"nullif({field},0)" for field in stamps]
        value = "coalesce(" + ",".join(values) + ",0)"
        stamp = (
            f"CASE WHEN typeof({value})='text' AND {value} GLOB '*[^0-9]*' "
            f"THEN CAST(round(unixepoch({value},'subsec') * 1000) AS INTEGER) "
            f"WHEN CAST({value} AS INTEGER) > 100000000000 THEN CAST({value} AS INTEGER) "
            f"ELSE CAST({value} AS INTEGER)*1000 END"
        )
        return Layout(
            provider,
            accounts,
            "mp_id",
            "id",
            stamp,
            "title,pic_url,publish_time," + ",".join(fields),
        )
    raise ValueError("unsupported WeChat archive layout")


def _text_post_title(title: str, body: str) -> str:
    """Use the opening words when WeChat fills the title with the whole post."""
    maximum = 60
    title_words = "".join(title.split())
    if len(title_words) <= maximum:
        return title
    article = BeautifulSoup(f"<div>{body}</div>", "html.parser")
    for line_break in article.find_all("br"):
        line_break.replace_with("\n")
    lines = [" ".join(line.split()) for line in article.get_text().splitlines() if line.strip()]
    if title_words != "".join("".join(lines).split()):
        return title
    first_line = lines[0]
    if len(first_line) <= maximum:
        return first_line
    opening = re.match(r"^.{8,59}?[。！？!?]", first_line)
    return opening[0] if opening else first_line[: maximum - 1].rstrip() + "…"


def _weread_article_link(mp_id: str, entry_key: str, link: str) -> str:
    """We-MP-RSS prefixes a WeRead review ID with the numeric publisher ID."""
    match = re.fullmatch(
        r"([1-9][0-9]{4,18})-([1-9][0-9]{4,18})_([a-zA-Z0-9_~-]{6,100})", entry_key
    )
    if not match:
        return ""
    publisher = mp_id.removeprefix("MP_WXS_")
    if match[1] != publisher or match[2] != publisher:
        raise ValueError("WeRead article belongs to another account")
    # WeRead substitutes a tilde for underscores in its review ID. Older
    # We-MP-RSS versions copied that spelling into the original WeChat link.
    old_link = f"https://mp.weixin.qq.com/s/{match[3]}"
    original = old_link.replace("~", "_")
    if article_url(link, mp_id) not in (old_link, original):
        raise ValueError("WeRead review ID does not match the original link")
    return original


def _archived_title(value: str) -> str:
    # Preserve the visible order of explicitly reversed Han text before
    # removing invisible layout marks in the index.
    value = re.sub(r"\u202e([\u3400-\u9fff]+)\u202c", lambda match: match[1][::-1], value)
    return re.sub(r"(?<=[\u3400-\u9fff])\u200b+(?=[\u3400-\u9fff])", "", value).strip("\u200b")


def from_row(row: sqlite3.Row, account: Account, provider: str) -> Post:
    if row["stamp"] is None or row["entry_key"] is None:
        raise ValueError("invalid observation cursor")
    if provider == "wechatmp":
        article = json.loads(row["raw_json"])["article"]
        state = "available"
        if article.get("is_deleted"):
            state = "deleted"
        elif article.get("is_pay_subscribe") or article.get("ban_flag") or article.get("checking"):
            state = "restricted"
        # The card thumbnail can be a square crop. Prefer the original slides
        # for picture posts, otherwise a publisher-provided landscape cover.
        slides = []
        if state == "available" and article.get("item_show_type") == 8:
            for picture in article.get("share_imageinfo") or []:
                url = image_url(picture.get("cdn_url")) or image_url(picture.get("cover_url"))
                if url:
                    slides.append(url)
        cover = (
            slides[0]
            if slides
            else image_url(article.get("pic_cdn_url_16_9"))
            or image_url(article.get("pic_cdn_url_235_1"))
            or row["cover"]
            or ""
        )
        title = text(row["title"])
        body = "".join(f'<p><img src="{escape(url, quote=True)}"></p>' for url in slides)
        # Text announcements have their own content field. Their card title
        # may duplicate or truncate it, and a digest is never a substitute.
        if state == "available" and article.get("item_show_type") == 10:
            content = article.get("content")
            if isinstance(content, str) and (cleaned := clean_body(content, account.mp_id)):
                title = _text_post_title(title, cleaned)
                # Keep line breaks around inline links after stripping markup
                # and attributes that can contain transport information.
                body = "<div>" + "<br/>".join(cleaned.splitlines()) + "</div>"
        archived_title = _archived_title(title)
        summary = text(row["digest"])
        if archived_title != title and plain(summary) == plain(title):
            summary = ""
        return Post(
            account.mp_id,
            row["link"],
            archived_title,
            timestamp(row["sent_time"] or row["create_time"] or row["update_time"]),
            timestamp(row["update_time"]),
            text(row["author_name"]),
            summary,
            cover,
            body,
            state=state,
            aid=article.get("aid") or "",
            gallery_size=len(slides),
            albums=tuple(
                text(album["title"])
                for album in (article.get("appmsg_album_infos") or [])
                if isinstance(album, dict) and isinstance(album.get("title"), str)
            ),
        )
    state = "available"
    if provider == "we-mp-rss":
        if row["status"] == 1000:
            state = "deleted"
        elif row["status"] not in (1, 4):
            state = "restricted"
    link = (
        f"https://mp.weixin.qq.com/s/{row['entry_key']}"
        if provider == "wewe-rss"
        else row["url"] or ""
    )
    entry_key = str(row["entry_key"])
    weread_link = (
        _weread_article_link(account.mp_id, entry_key, link) if provider == "we-mp-rss" else ""
    )
    # We-MP-RSS records the collection time for latest-only WeRead entries.
    published = 0 if weread_link else timestamp(row["publish_time"])
    body = ""
    if state == "available":
        rendered, original = (row["content_html"] or "").strip(), (row["content"] or "").strip()
        # The cached HTML can rewrite image links to the subscriber service.
        if weread_link:
            body = clean_body(original, account.mp_id) or clean_body(rendered, account.mp_id)
        else:
            body = clean_body(rendered or original, account.mp_id)
    # Collection timestamps control scanning. Neither database's local update
    # clock is evidence that the publisher edited the original article.
    return Post(
        account.mp_id,
        weread_link or link,
        text(row["title"]),
        published,
        published,
        summary=text(row["description"]),
        cover=row["pic_url"] or "",
        body=body,
        state=state,
        aid=rss_item_id(entry_key, account.mp_id) if provider == "we-mp-rss" else "",
        allow_undated=bool(weread_link),
    )


def rows(
    db: sqlite3.Connection, schema: Layout, owner: str, cursor: dict, backfill: bool, limit: int
) -> Iterator[sqlite3.Row]:
    # All identifiers and expressions come from layout(), never from the archive itself.
    order = schema.key if backfill else f"{schema.stamp},{schema.key}"
    where = f"{schema.owner}=?"
    args: list = [owner]
    if "through" in cursor:
        where += f" AND {schema.key}<=?"
        args.append(cursor["through"])
    if "key" in cursor:
        if backfill:
            where += f" AND {schema.key}>?"
            args.append(cursor["key"])
        else:
            where += f" AND ({order})>(?,?)"
            args.extend([cursor["stamp"], cursor["key"]])
    elif "stamp" in cursor:
        # Re-read the boundary timestamp. Several observations can share one second.
        where += f" AND {schema.stamp}>=?"
        args.append(cursor["stamp"])
    query = (
        f"SELECT {schema.key} AS entry_key, {schema.stamp} AS stamp, {schema.columns} "
        f"FROM articles WHERE {where} ORDER BY {order} LIMIT ?"
    )
    yield from db.execute(query, (*args, limit if limit else -1))


def _import_account(
    target: sqlite3.Connection,
    source: sqlite3.Connection,
    schema: Layout,
    owner: str,
    origin: str,
    mode: str,
    limit: int,
    restart: bool,
) -> dict:
    account = schema.accounts[owner]
    mp_id = account.mp_id
    backfill = mode == "backfill"
    cursor, done = progress(target, mp_id, origin, mode)
    if restart or (mode == "recheck" and done):
        cursor, done = {}, False
    elif done:
        if backfill:
            return {"source_id": account.source_id, "scanned": 0, "complete": True}
        cursor.pop("key", None)
    stats: Counter[str] = Counter()
    try:
        if backfill and "high" not in cursor:
            # Freeze the watermark before the first page. On resume, an arrival
            # below our last key must still be visible to the first head scan.
            high = source.execute(
                f"SELECT MAX({schema.stamp}) FROM articles WHERE {schema.owner}=?", (owner,)
            ).fetchone()[0]
            if high is not None:
                cursor["high"] = high
        if mode == "recheck" and "through" not in cursor:
            # Finish this pass even when new keys arrive faster than we read.
            # Keep the ordinary incremental scan responsible for fresh arrivals.
            cursor["through"] = source.execute(
                f"SELECT MAX({schema.key}) FROM articles WHERE {schema.owner}=?", (owner,)
            ).fetchone()[0]
        stream = rows(
            source, schema, owner, cursor, backfill or mode == "recheck", limit + 1 if limit else 0
        )
        for batch in batched(stream, 200):
            more = bool(limit and stats["scanned"] + len(batch) > limit)
            if more:
                batch = batch[: limit - stats["scanned"]]
            delta: Counter[str] = Counter()
            with target:
                for row in batch:
                    # Pending, failed and fetching refer to the body fetch,
                    # not to the availability of the published article.
                    if schema.provider == "we-mp-rss" and row["status"] in (3, 5, 6):
                        delta["deferred"] += 1
                        continue
                    post = from_row(row, account, schema.provider)
                    observed = (
                        timestamp(row["stamp"]) * 1000
                        if schema.provider == "wechatmp"
                        else int(row["stamp"])
                    )
                    delta[save_post(target, post, schema.provider, observed=observed)] += 1
                if batch:
                    last = batch[-1]
                    next_cursor = {"key": last["entry_key"], "stamp": last["stamp"]}
                    if backfill:
                        next_cursor["high"] = cursor["high"]
                    if mode == "recheck":
                        next_cursor["through"] = cursor["through"]
                    checkpoint(target, mp_id, origin, mode, next_cursor)
            if batch:
                cursor = next_cursor
            stats.update(delta)
            stats["scanned"] += len(batch)
            if more:
                return {"source_id": account.source_id, **stats, "complete": False}
        with target:
            checkpoint(target, mp_id, origin, mode, cursor, complete=True)
            if (
                backfill
                and "high" in cursor
                and not progress(target, mp_id, origin, "incremental")[0]
            ):
                checkpoint(
                    target, mp_id, origin, "incremental", {"stamp": cursor["high"]}, complete=True
                )
    except (ValueError, TypeError, AttributeError, KeyError, OverflowError, sqlite3.Error):
        with target:
            checkpoint(target, mp_id, origin, mode, cursor, error="invalid_input")
        return {
            "source_id": account.source_id,
            **stats,
            "complete": False,
            "error": "invalid_input",
        }
    return {"source_id": account.source_id, **stats, "complete": True}


def import_archive(
    target: sqlite3.Connection,
    path: Path,
    selectors: list[str],
    *,
    mode: str,
    limit: int = 0,
    restart: bool = False,
    allowed: set[str] | None = None,
    recheck: int = 0,
) -> list[dict]:
    if mode not in {"incremental", "backfill"} or limit < 0 or not 0 <= recheck <= 1000:
        raise ValueError("invalid import options")
    if recheck and mode != "incremental":
        raise ValueError("recheck requires incremental mode")
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as source:
        source.row_factory = sqlite3.Row
        source.execute("PRAGMA query_only=ON")
        source.execute("PRAGMA trusted_schema=OFF")
        source.execute("PRAGMA temp_store=MEMORY")
        source.execute("BEGIN")
        schema = layout(source)
        if not schema.accounts:
            raise ValueError("archive has no WeChat accounts")
        origin = (
            schema.provider + ":" + hashlib.sha256(str(path.resolve()).encode()).hexdigest()[:16]
        )
        if allowed is None:
            register(target, schema.accounts.values())
        wanted = {a.mp_id for a in accounts_in(target, selectors)}
        if allowed is not None:
            wanted &= allowed
        if selectors and not wanted <= {a.mp_id for a in schema.accounts.values()}:
            raise ValueError("selected account absent from input")
        results = []
        for owner, account in schema.accounts.items():
            if account.mp_id not in wanted:
                continue
            report = _import_account(target, source, schema, owner, origin, mode, limit, restart)
            # We-MP-RSS can finish a body or record a deletion without
            # advancing updated_at_millis. Rotate through stable article IDs
            # without resetting the high-water mark or an operator's backfill.
            if recheck and schema.provider == "we-mp-rss" and report["complete"]:
                check = _import_account(
                    target, source, schema, owner, origin, "recheck", recheck, restart
                )
                report["rechecked"] = check.get("scanned", 0)
                for key in ("scanned", "unchanged", "inserted", "updated", "deferred"):
                    if key in check:
                        report[key] = report.get(key, 0) + check[key]
                if "error" in check:
                    report.update(error=check["error"], complete=False)
            results.append(report)
        return results
