"""Import files deliberately exported by the operator. Never run page JavaScript."""

from __future__ import annotations

import csv
import io
import re
import sqlite3
import xml.etree.ElementTree as ET
from collections import Counter

from bs4 import BeautifulSoup

from .archive import row_albums, save_post
from .feeds import (
    AID,
    ALBUM_DOMAIN,
    CAMPUS,
    CONTENT,
    CREATOR,
    GALLERY,
    LIMIT_BYTES,
    TIME_SOURCE,
    feed_channel,
    parse_channel,
)
from .records import Account, Post, clean_body, text, timestamp
from .snapshots import archived_items


def saved_article(data: bytes, account: Account) -> Post:
    """Only a saved public article with an account, permanent link and date is usable."""
    soup = BeautifulSoup(data.decode("utf-8-sig"), "html.parser")

    def find(selector: str, attr: str = "") -> str:
        el = soup.select_one(selector)
        if el is None:
            return ""
        return text(el.get(attr) if attr else el.get_text(" ", strip=True))

    owner = find("#js_name") or find('meta[property="og:site_name"]', "content")
    if not account.matches(owner):
        raise ValueError("unexpected account")
    url = find('link[rel="canonical"]', "href") or find('meta[property="og:url"]', "content")
    published = find('meta[property="article:published_time"]', "content") or find("#publish_time")
    published = re.sub(r"年|月", "-", published).replace("日", "").strip()
    date = timestamp(published)
    root = soup.select_one("#js_content")
    if not root or soup.select_one("#js_pay_area, #js_pay_desc, .paywall"):
        raise ValueError("not an available public article")
    body = clean_body(root.decode_contents(), account.mp_id)
    if not body:
        raise ValueError("no usable article body")
    return Post(
        account.mp_id,
        url,
        find("#activity-name") or find('meta[property="og:title"]', "content"),
        date,
        date,
        author=find('meta[name="author"]', "content"),
        summary=find('meta[property="og:description"]', "content"),
        cover=find('meta[property="og:image"]', "content"),
        body=body,
    )


def _read_file(data: bytes, kind: str, account: Account, filename: str) -> list[tuple[Post, str]]:
    if not 0 < len(data) <= LIMIT_BYTES:
        raise ValueError("invalid export size")
    if kind in {"rss", "xml"}:
        channel = feed_channel(data, allow_atom=True)
        snapshot = archived_items(channel, account, filename)
        items = (
            parse_channel(channel, account, "export")
            if snapshot is None
            else [(post, "wechat-feeds") for post in snapshot]
        )
    elif kind in {"html", "htm"}:
        items = [(saved_article(data, account), "export")]
    elif kind == "csv":
        items = []
        for row in csv.DictReader(io.StringIO(data.decode("utf-8-sig"), newline="")):
            if row.get("id") != account.mp_id or row.get("state", "available") != "available":
                raise ValueError("CSV must contain public articles from one account")
            date = text(row["published"])
            unknown = date == "unknown"
            published = 0 if unknown else timestamp(date)
            post = Post(
                account.mp_id,
                row["url"],
                text(row["title"]),
                published,
                timestamp(text(row.get("updated"))) or published,
                text(row.get("author")),
                text(row.get("summary")),
                row.get("cover", ""),
                clean_body(row.get("body", ""), account.mp_id),
                allow_undated=unknown,
            )
            items.append((post, "export"))
    else:
        raise ValueError("unsupported article file")
    if not items or len(items) > 10000:
        raise ValueError("empty or oversized batch")
    return items


def read_file(data: bytes, kind: str, account: Account, *, filename: str = "") -> list[Post]:
    """Read a local file without changing the ledger."""
    return [post for post, _ in _read_file(data, kind, account, filename)]


def import_file(
    db: sqlite3.Connection, account: Account, data: bytes, kind: str, *, filename: str = ""
) -> dict:
    posts = _read_file(data, kind, account, filename)
    with db:
        result = Counter(save_post(db, post, origin) for post, origin in posts)
    return {"source_id": account.source_id, "scanned": len(posts), **result}


def rss_bytes(
    db: sqlite3.Connection, account: Account, link: str, limit: int, offset: int
) -> bytes:
    from email.utils import formatdate

    root = ET.Element("rss", version="2.0")
    channel = ET.SubElement(root, "channel")
    for tag, value in (("title", account.name), ("link", link), ("description", account.name)):
        ET.SubElement(channel, tag).text = value
    for post in db.execute(
        """SELECT * FROM posts WHERE mp_id=? AND state='available'
            ORDER BY published DESC,url LIMIT ? OFFSET ?""",
        (account.mp_id, limit, offset),
    ):
        item = ET.SubElement(channel, "item")
        for tag, value in (
            ("title", post["title"]),
            ("link", post["url"]),
            ("guid", post["url"]),
            ("pubDate", formatdate(post["published"], usegmt=True) if post["published"] else ""),
            (TIME_SOURCE, "wechat-feeds" if post["origin"] == "wechat-feeds" else ""),
            (CAMPUS, post["campus_url"]),
            (AID, post["aid"]),
            (GALLERY, str(post["gallery_size"]) if post["gallery_size"] else ""),
            ("description", post["summary"]),
            (CREATOR, post["author"]),
            (CONTENT, post["body"]),
        ):
            if value:
                ET.SubElement(item, tag).text = value
        for album in row_albums(post):
            ET.SubElement(item, "category", domain=ALBUM_DOMAIN).text = album
        if post["cover"]:
            ET.SubElement(
                item,
                "enclosure",
                url=post["cover"],
                length="0",
                type="image/" + ("png" if "wx_fmt=png" in post["cover"] else "jpeg"),
            )
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)
