"""Read account RSS from an operator-supplied instance without invoking update endpoints."""

from __future__ import annotations

import hashlib
import re
import sqlite3
import xml.etree.ElementTree as ET
from collections import Counter
from urllib.parse import urlencode, urlsplit

import httpx
from defusedxml import ElementTree as SafeET

from ..http import Fetcher
from .archive import checkpoint, progress, save_post
from .records import Account, Post, clean_body, rss_item_id, text, timestamp

LIMIT_BYTES = 12 * 1024 * 1024
PROVIDERS = ("we-mp-rss", "wewe-rss")
ATOM = "{http://www.w3.org/2005/Atom}"
CONTENT = "{http://purl.org/rss/1.0/modules/content/}encoded"
CREATOR = "{http://purl.org/dc/elements/1.1/}creator"
ALBUM_DOMAIN = "https://github.com/Life-USTC/crawler/wechat"
WECHAT = "{" + ALBUM_DOMAIN + "}"
CAMPUS = WECHAT + "campus"
AID = WECHAT + "aid"
GALLERY = WECHAT + "gallery"
TIME_SOURCE = WECHAT + "timeSource"


def feed_channel(data: bytes, *, allow_atom: bool = False) -> ET.Element:
    if not data or len(data) > LIMIT_BYTES:
        raise ValueError("invalid feed size")
    doc = SafeET.fromstring(data, forbid_dtd=True, forbid_entities=True, forbid_external=True)
    if allow_atom and doc.tag == ATOM + "feed":
        return doc
    channel = doc.find("channel")
    if doc.tag != "rss" or channel is None or len(doc.findall("channel")) != 1:
        raise ValueError("not an account feed")
    return channel


def parse_feed(data: bytes, account: Account) -> list[Post]:
    return [post for post, _ in parse_channel(feed_channel(data), account, "export")]


def parse_channel(channel: ET.Element, account: Account, origin: str) -> list[tuple[Post, str]]:
    name = text(channel.findtext("title"))
    link = text(channel.findtext("link"))
    match = re.search(r"/feeds?/(MP_WXS_[0-9]+)\.rss(?:[?#]|$)", link)
    if not name or not account.matches(name) or (match and match[1] != account.mp_id):
        raise ValueError("feed identity mismatch")
    if any(n.tag in {"error", "entry"} for n in channel):
        raise ValueError("malformed account feed")
    posts = []
    for entry in channel.findall("item"):
        published = timestamp(text(entry.findtext("pubDate")))
        enclosure = entry.find("enclosure")
        cover = enclosure.get("url", "") if enclosure is not None else ""
        body = entry.findtext(CONTENT, "").strip()
        # Some We-MP-RSS versions escape an additional literal CDATA wrapper.
        if body.startswith("<![CDATA[") and body.endswith("]]>"):
            body = body[9:-3]
        cleaned = clean_body(body, account.mp_id)
        count = int(entry.findtext(GALLERY, "0"))
        if count and count != cleaned.count("<img "):
            raise ValueError("inconsistent gallery size")
        post = Post(
            account.mp_id,
            text(entry.findtext("link")),
            text(entry.findtext("title")),
            published,
            published,
            author=text(entry.findtext(CREATOR) or entry.findtext("author")),
            summary=text(entry.findtext("description")),
            cover=cover,
            body=cleaned,
            aid=text(entry.findtext(AID)) or rss_item_id(text(entry.findtext("id")), account.mp_id),
            gallery_size=count,
            campus_url=text(entry.findtext(CAMPUS)),
            albums=tuple(
                category.text or ""
                for category in entry.findall("category")
                if category.get("domain") == ALBUM_DOMAIN
            ),
        )
        # A channel may contain both historical snapshots and newer originals.
        # Keep the weaker date evidence across local file and RSS round trips.
        markers = entry.findall(TIME_SOURCE)
        if markers and (len(markers) != 1 or markers[0].text != "wechat-feeds" or not published):
            raise ValueError("invalid snapshot time source")
        posts.append((post, "wechat-feeds" if markers else origin))
    return posts


def base_url(value: str) -> str:
    url = urlsplit(value)
    if (
        not url.hostname
        or url.username is not None
        or url.password is not None
        or url.query
        or url.fragment
    ):
        raise ValueError("supply a feed origin with no credentials or query")
    if url.scheme != "https" and not (
        url.scheme == "http" and url.hostname in ("localhost", "127.0.0.1", "::1")
    ):
        raise ValueError("use HTTPS or a local instance")
    if not re.fullmatch(r"(?:/[A-Za-z0-9_-]+)*/?", url.path) or "\\" in url.netloc:
        raise ValueError("invalid feed path")
    return value.rstrip("/")


def feed_url(base: str, provider: str, account: Account, size: int, position: int) -> str:
    if provider == "we-mp-rss":
        path = "feed"
        params = {"limit": size, "offset": position}
    else:
        path = "feeds"
        params = {"limit": size, "page": position + 1}
    return f"{base}/{path}/{account.mp_id}.rss?{urlencode(params)}"


async def _anonymous(request: httpx.Request) -> None:
    request.headers.pop("Cookie", None)


async def fetch_feeds(
    db: sqlite3.Connection,
    accounts: list[Account],
    *,
    base: str,
    provider: str,
    mode: str,
    page_size: int = 20,
    max_pages: int = 5,
    restart: bool = False,
    transport: httpx.AsyncBaseTransport | None = None,
    delay: float = 1.0,
) -> list[dict]:
    if provider not in PROVIDERS or mode not in {"incremental", "backfill"}:
        raise ValueError("unknown feed mode")
    if not 1 <= page_size <= 100 or not 1 <= max_pages <= 1000:
        raise ValueError("invalid feed bounds")
    base = base_url(base)
    origin = provider + ":" + hashlib.sha256(f"{base}/{page_size}".encode()).hexdigest()[:16]
    fetcher = Fetcher(
        delay=delay,
        retries=0,
        max_body_bytes=LIMIT_BYTES,
        transport=transport,
        user_agent="Life-USTC-RSS/1.0 (+https://github.com/Life-USTC/crawler)",
    )
    fetcher.client.follow_redirects = False
    fetcher.client.event_hooks["request"].append(_anonymous)
    results = []
    try:
        for account in accounts:
            cursor, complete = progress(db, account.mp_id, origin, mode)
            if restart or (complete and mode == "incremental"):
                cursor, complete = {}, False
            counts: Counter[str] = Counter()
            error = ""
            if not complete:
                for _ in range(max_pages):
                    position = cursor.get("position", 0)
                    response = await fetcher.fetch(
                        feed_url(base, provider, account, page_size, position)
                    )
                    if response.blocked_by_robots:
                        error = "robots_" + str(response.robots_reason)
                        break
                    if response.status != 200 or response.error:
                        error = (
                            f"http_{response.status}"
                            if response.status not in (0, 200)
                            else "read_failed"
                        )
                        break
                    try:
                        posts = parse_channel(feed_channel(response.body), account, provider)
                        fingerprint = hashlib.sha256(
                            "\n".join(p.url for p, _ in posts).encode()
                        ).hexdigest()
                        recent = cursor.get("recent", [])
                        if posts and fingerprint in recent:
                            error = "repeated_page"
                            break
                        with db:
                            changes = Counter(save_post(db, p, source) for p, source in posts)
                            # Finish a head scan only after two entire overlap pages. A pinned
                            # item, one old article, or a short server-capped page proves little.
                            known = (
                                cursor.get("known", 0) + 1
                                if changes["unchanged"] == len(posts)
                                else 0
                            )
                            complete = not posts or (mode == "incremental" and known >= 2)
                            next_cursor = {
                                "position": position
                                + (len(posts) if provider == "we-mp-rss" else 1),
                                "known": known,
                                "recent": (recent + [fingerprint])[-8:],
                            }
                            checkpoint(
                                db, account.mp_id, origin, mode, next_cursor, complete=complete
                            )
                        cursor = next_cursor
                        counts.update(changes)
                        counts["pages"] += 1
                        counts["scanned"] += len(posts)
                        if complete:
                            break
                    except (ET.ParseError, ValueError, TypeError, LookupError, OverflowError):
                        error = "invalid_feed"
                        break
            result = {"source_id": account.source_id, **counts, "complete": complete}
            if error:
                with db:
                    checkpoint(db, account.mp_id, origin, mode, cursor, error=error)
                result["error"] = error
            results.append(result)
            if (
                error.startswith("robots_")
                or error in {"http_401", "http_403", "http_429", "read_failed"}
                or error.startswith("http_5")
            ):
                # Stop all requests to this host on a service-wide failure.
                break
    finally:
        await fetcher.close()
    return results
