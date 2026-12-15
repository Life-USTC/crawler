"""Read saved hellodword/wechat-feeds metadata without contacting its former hosts."""

from __future__ import annotations

import base64
import xml.etree.ElementTree as ET
from urllib.parse import urlsplit

from .feeds import ATOM
from .records import Account, Post, article_url, from_biz, text, timestamp

SUFFIX = " | wechat-feeds"


def _one(parent: ET.Element, key: str) -> ET.Element:
    nodes = parent.findall(key)
    if len(nodes) != 1:
        raise ValueError("missing or ambiguous snapshot field")
    return nodes[0]


def _field(parent: ET.Element, key: str) -> str:
    return text(_one(parent, key).text)


def _atom_entry(entry: ET.Element, account: Account) -> Post:
    link = _one(entry, ATOM + "link")
    url = article_url(link.get("href", ""), account.mp_id)
    updated = _field(entry, ATOM + "updated")
    date = timestamp(updated)
    expected = f"tag:mp.weixin.qq.com,{updated[:10]}:{url.removeprefix('https://mp.weixin.qq.com')}"
    if link.get("rel") != "alternate" or _field(entry, ATOM + "id") != expected:
        raise ValueError("archived article identity mismatch")
    return Post(account.mp_id, url, _field(entry, ATOM + "title"), date, date)


def archived_items(channel: ET.Element, account: Account, filename: str) -> list[Post] | None:
    """Return None for ordinary RSS. Archived items only attest to a link, title and feed date."""
    atom = channel.tag == ATOM + "feed"
    if not atom and not text(channel.findtext("title")).endswith(SUFFIX):
        host = urlsplit(text(channel.findtext("link"))).hostname or ""
        if host != "wechat.privacyhide.com" and not host.endswith(".favicon.privacyhide.com"):
            return None
    name = _field(channel, ATOM + "title" if atom else "title")
    if not name.endswith(SUFFIX) or name.removesuffix(SUFFIX) not in (
        account.name,
        *account.aliases,
    ):
        raise ValueError("archived feed name mismatch")

    digits = account.mp_id.removeprefix("MP_WXS_")
    label = base64.b64encode(digits.encode()).decode()
    try:
        file_id = from_biz(filename.removesuffix(".xml"))
    except ValueError:
        file_id = None
    if file_id and file_id != account.mp_id:
        raise ValueError("conflicting snapshot file name")
    # Early snapshots identify the account only in their original file name.
    if atom:
        if (
            filename != label + ".xml"
            or _field(channel, ATOM + "id") != "https://github.com/hellodword/wechat-feeds"
        ):
            raise ValueError("archived Atom identity mismatch")
        return [_atom_entry(entry, account) for entry in channel.findall(ATOM + "entry")]

    # Later files include the case-sensitive ID in the icon URL. Never fetch it.
    link = _field(channel, "link")
    icon = f"http://{label.rstrip('=')}.favicon.privacyhide.com/favicon.ico"
    if link != icon and not (
        link == "https://wechat.privacyhide.com/" and filename == label + ".xml"
    ):
        raise ValueError("archived RSS identity mismatch")
    if any(n.tag in {"error", "entry", ATOM + "entry"} for n in channel):
        raise ValueError("malformed archived feed")
    posts = []
    for entry in channel.findall("item"):
        # content:encoded repeats the title and is not evidence of a full body.
        date = timestamp(_field(entry, "pubDate"))
        posts.append(Post(account.mp_id, _field(entry, "link"), _field(entry, "title"), date, date))
    return posts
