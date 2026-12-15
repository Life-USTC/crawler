"""Verified campus citations from the existing public crawl, without fetching WeChat pages."""

from __future__ import annotations

import csv
import hashlib
import re
import sqlite3
from collections import Counter
from contextlib import closing
from itertools import batched
from pathlib import Path
from urllib.parse import urlsplit

from bs4 import BeautifulSoup

from .archive import checkpoint, progress, save_post
from .records import (
    MAX_CONTENT,
    Account,
    Post,
    article_url,
    campus_reference,
    clean_body,
    item_id,
    plain,
    text,
    timestamp,
)


def _title(value: str) -> str:
    value = plain(text(value)).strip("《》")
    value = re.sub(r"[（(]转自[^()（）]{1,50}公众号[）)]$", "", value).strip()
    if not 5 <= len(value) <= 200 or re.search(
        r"https?://|附件|\.docx?|\.xlsx?|\.pdf|申请表|会议室|会议号|会议密码|zoom\b|点击(?:这里|查看|阅读)|扫码|(?:^|\D)1[3-9]\d{9}(?:\D|$)",
        value,
        re.I,
    ):
        return ""
    return value


def _dated_copy(db: sqlite3.Connection, account: Account, soup: BeautifulSoup, title: str) -> str:
    """A title by itself is never evidence of identity, even on an official site."""
    owner = soup.select_one("#js_name,#post-user,.rich_media_meta_nickname")
    date = soup.select_one("#publish_time,#post-date")
    if not owner or not date or not account.matches(owner.get_text(strip=True)):
        return ""
    when = date.get_text(strip=True)
    if not re.fullmatch(r"\d{4}-\d\d-\d\d(?: \d\d:\d\d)?", when):
        return ""
    try:
        start = timestamp(when)
    except ValueError:
        return ""
    end = start + (60 if ":" in when else 86400)
    matches = db.execute(
        """SELECT url FROM posts WHERE mp_id=? AND state='available' AND title=?
                        AND published>=? AND published<? LIMIT 2""",
        (account.mp_id, title, start, end),
    ).fetchall()
    return matches[0][0] if len(matches) == 1 else ""


def _extract(db: sqlite3.Connection, account: Account, source: str, raw: bytes) -> list[Post]:
    if not campus_reference(source) or not any(
        token in raw for token in (b"mp.weixin.qq.com/", b"rich_media_content", b"js_content")
    ):
        return []
    soup = BeautifulSoup(raw.decode("utf-8", errors="replace"), "html.parser")
    if soup.select_one("#js_pay_area, #js_pay_desc, .paywall"):
        return []
    links = {}
    anchors = soup.select('a[href*="mp.weixin.qq.com/"]')
    for a in anchors:
        try:
            link = article_url(a["href"], account.mp_id)
        except ValueError:
            continue
        if not item_id(link):
            # A short link has no publisher ID. Its embedding host cannot prove ownership.
            continue
        label = _title(a.get_text(" ", strip=True))
        if link not in links or (not links[link] and label):
            links[link] = label
    root = soup.select_one("#js_content,.rich_media_content")
    if root:
        heading = soup.select_one("#activity-name,.rich_media_title") or soup.title
        title = _title(heading.get_text(" ", strip=True)) if heading else ""
        link = ""
        if title and len(anchors) == 1 and len(links) == 1:
            anchor = anchors[0]
            around = anchor.parent.get_text(" ", strip=True)
            owner = soup.select_one("#js_name,#post-user")
            if (owner and account.matches(owner.get_text(strip=True))) or re.search(
                r"原文\s*链接|转载|转发自", around + " " + root.get_text(" ", strip=True)[-120:]
            ):
                link = next(iter(links))
        elif title and not links:
            link = _dated_copy(db, account, soup, title)
        if link and len(root.get_text(strip=True)) >= 100:
            body = clean_body(root.decode_contents(), account.mp_id)
            if body:
                return [Post(account.mp_id, link, title, 0, 0, body=body, campus_url=source)]
    posts = []
    for link, label in links.items():
        if not label:
            continue
        if db.execute(
            "SELECT 1 FROM posts WHERE mp_id=? AND aid=? AND aid!=''",
            (account.mp_id, item_id(link)),
        ).fetchone():
            continue
        # Neither the campus listing date nor our observation time is a WeChat publication date.
        posts.append(Post(account.mp_id, link, label, 0, 0, campus_url=source))
    return posts


def _page(path: Path, digest: str) -> bytes:
    if not re.fullmatch("[0-9a-f]{64}", digest):
        raise ValueError("invalid page digest")
    with (path / "pages" / (digest + ".html")).open("rb") as f:
        raw = f.read(MAX_CONTENT + 1)
    if len(raw) > MAX_CONTENT:
        return b""
    if hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError("stale page digest")
    return raw


def _import_host(
    target: sqlite3.Connection,
    source: sqlite3.Connection,
    path: Path,
    account: Account,
    host: str,
    mode: str,
    limit: int,
    restart: bool,
) -> dict:
    origin = "campus:" + host + ":" + hashlib.sha256(str(path.resolve()).encode()).hexdigest()[:12]
    cursor, done = progress(target, account.mp_id, origin, mode)
    report = {"source_id": account.source_id, "host": host}
    if restart:
        cursor = {}
    elif done:
        if mode == "backfill":
            return {**report, "scanned": 0, "complete": True}
        cursor.pop("url", None)
    stats: Counter[str] = Counter()
    try:
        # The crawler stores page blobs by digest. Read neither arbitrary raw_path
        # values nor redirected, private, failed or robots-blocked pages.
        rows = source.execute(
            """SELECT url,sha256,fetched_at FROM pages
            WHERE (url GLOB ? OR url GLOB ?) AND status=200 AND access_mode='public'
            AND blocked_by_robots=0 AND raw_path!='' AND (final_url=url OR final_url='')
            AND (fetched_at,url)>(?,?) ORDER BY fetched_at,url LIMIT ?""",
            (
                f"http://{host}/*",
                f"https://{host}/*",
                cursor.get("stamp", ""),
                cursor.get("url", ""),
                limit + 1 if limit else -1,
            ),
        )
        for batch in batched(rows, 100):
            if limit and stats["scanned"] + len(batch) > limit:
                batch = batch[: limit - stats["scanned"]]
                more = True
            else:
                more = False
            if batch:
                items = []
                for url, digest, stamp in batch:
                    if campus_reference(url) and urlsplit(url).hostname == host:
                        items.extend(_extract(target, account, url, _page(path.parent, digest)))
                candidate = {"stamp": batch[-1][2], "url": batch[-1][0]}
                with target:
                    changes = Counter(save_post(target, item, "campus") for item in items)
                    checkpoint(target, account.mp_id, origin, mode, candidate)
                stats.update(changes)
                stats["scanned"] += len(batch)
                cursor = candidate
            if more:
                return {**report, **stats, "complete": False}
        with target:
            checkpoint(target, account.mp_id, origin, mode, cursor, complete=True)
            if (
                mode == "backfill"
                and cursor
                and not progress(target, account.mp_id, origin, "incremental")[0]
            ):
                checkpoint(
                    target,
                    account.mp_id,
                    origin,
                    "incremental",
                    {"stamp": cursor["stamp"]},
                    complete=True,
                )
    except (ValueError, OSError, sqlite3.Error):
        with target:
            checkpoint(target, account.mp_id, origin, mode, cursor, error="invalid_campus_page")
        return {**report, **stats, "complete": False, "error": "invalid_campus_page"}
    return {**report, **stats, "complete": True}


def import_campus(
    db: sqlite3.Connection,
    path: Path,
    catalog: Path,
    accounts: list[Account],
    *,
    mode: str,
    limit: int = 0,
    restart: bool = False,
) -> list[dict]:
    if mode not in {"backfill", "incremental"} or limit < 0:
        raise ValueError("invalid campus scan")
    selected = {a.mp_id: a for a in accounts}
    with catalog.open(encoding="utf-8-sig", newline="") as stream:
        rules = [
            (selected[row["id"]], host)
            for row in csv.DictReader(stream)
            if row["id"] in selected
            for host in row.get("campus_hosts", "").split("|")
            if host
        ]
    if not rules or any(
        not re.fullmatch(r"(?:[a-z0-9-]+\.)+ustc\.edu\.cn", host) for _, host in rules
    ):
        raise ValueError("missing or invalid campus hosts")
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as source:
        source.execute("PRAGMA query_only=ON")
        source.execute("PRAGMA trusted_schema=OFF")
        source.execute("PRAGMA temp_store=MEMORY")
        return [_import_host(db, source, path, a, host, mode, limit, restart) for a, host in rules]
