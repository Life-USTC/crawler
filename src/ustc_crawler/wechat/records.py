"""Normalize only the public fields shared by supported archive and feed formats."""

from __future__ import annotations

import base64
import binascii
import html
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from urllib.parse import parse_qs, urlencode, urlsplit
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup, Comment

from ..models import sanitize_text

SHANGHAI = ZoneInfo("Asia/Shanghai")
MP_HOST = "mp.weixin.qq.com"
IMAGE_DOMAINS = {"qpic.cn", "qlogo.cn", "vpic.video.qq.com"}
MAX_CONTENT = 4 * 1024 * 1024


def text(value: str | None) -> str:
    return sanitize_text(html.unescape(value or "")).strip()


def campus_reference(url: str) -> bool:
    return bool(
        re.fullmatch(r"https?://(?:[a-zA-Z0-9-]+\.)+ustc\.edu\.cn/[a-zA-Z0-9_./%-]+", url)
        and ".." not in url
        and not re.search(r"(?i)%(?:2[eff]|5c|3[fF]|0[ad])", url)
    )


_UNSAFE_QUERY = re.compile(
    r"(?i)(?:^|[?&\s])(?:key|pass_ticket|session|ticket|token|auth|cookie|password|wxtoken|uin|access_token)=",
)


def plain(value: str) -> str:
    """Strip link markup from old digests and omit text carrying private URL fields."""
    if re.search(
        r"</?(?:a|b|br|p|div|span|img|script|style|iframe|form|object|svg)(?:\s|/?>)", value, re.I
    ):
        soup = BeautifulSoup(value, "html.parser")
        for element in soup.select("script,style,iframe,form,object,svg"):
            element.decompose()
        value = soup.get_text(" ", strip=True)
    if _UNSAFE_QUERY.search(value):
        return ""
    return " ".join(sanitize_text(value).split())


def account_id(value: str) -> str:
    if not re.fullmatch(r"MP_WXS_[1-9][0-9]{4,18}", value):
        raise ValueError("invalid account identifier")
    return value


def from_biz(value: str) -> str:
    try:
        decoded = base64.b64decode(
            value.rstrip("=") + "=" * (-len(value.rstrip("=")) % 4), validate=True
        )
        return account_id("MP_WXS_" + decoded.decode("ascii"))
    except (binascii.Error, ValueError, UnicodeError):
        raise ValueError("invalid public account identity") from None


@dataclass(frozen=True)
class Account:
    mp_id: str
    name: str
    aliases: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        account_id(self.mp_id)
        if not self.name.strip() or len(self.name) > 200:
            raise ValueError("invalid account name")
        if len(self.aliases) > 100 or any(not a.strip() or len(a) > 200 for a in self.aliases):
            raise ValueError("invalid account aliases")

    @property
    def source_id(self) -> str:
        return "wechat-" + self.mp_id.removeprefix("MP_WXS_")

    def matches(self, query: str) -> bool:
        def key(s: str) -> str:
            return "".join(s.split()).casefold()

        return key(query) in {
            key(x) for x in (self.source_id, self.mp_id, self.name, *self.aliases)
        }


def article_url(value: str, mp_id: str) -> str:
    """Keep permalinks, never transport/session parameters or local reader redirects."""
    url = urlsplit(text(value))
    if url.scheme not in ("https", "http") or url.netloc.lower() != MP_HOST:
        raise ValueError("invalid WeChat article origin")
    query = parse_qs(url.query, keep_blank_values=True, max_num_fields=80)
    if "__biz" in query and (len(query["__biz"]) != 1 or from_biz(query["__biz"][0]) != mp_id):
        raise ValueError("article belongs to another account")
    prefix = f"https://{MP_HOST}"
    if re.fullmatch(r"/s/[a-zA-Z0-9_~-]{6,100}", url.path):
        return prefix + url.path
    if url.path not in ("/s", "/mp/appmsg/show") or "__biz" not in query:
        raise ValueError("invalid article permalink")
    fields = ("mid", "idx", "sn") if url.path == "/s" else ("appmsgid", "itemidx", "sign")
    kept = {"__biz": base64.b64encode(mp_id.removeprefix("MP_WXS_").encode()).decode()}
    for name in fields:
        if name == "sign" and name not in query:
            continue
        pattern = r"[a-fA-F0-9]{32}" if name in ("sn", "sign") else r"[0-9]{1,20}"
        values = query.get(name, [])
        if len(values) != 1 or not re.fullmatch(pattern, values[0]):
            raise ValueError("incomplete article permalink")
        kept[name] = values[0]
    return prefix + url.path + "?" + urlencode(kept)


def image_url(value: str | None) -> str:
    try:
        url = urlsplit(text(value))
        host = url.hostname or ""
        if url.netloc.lower() != host or url.scheme not in ("http", "https", ""):
            return ""
        if not any(host == d or host.endswith("." + d) for d in IMAGE_DOMAINS):
            return ""
        if not re.fullmatch(r"/[A-Za-z0-9/_~.%-]+", url.path) or len(url.path) > 1800:
            return ""
        query = parse_qs(url.query, max_num_fields=40)
        fmt = query.get("wx_fmt", [""])[0]
        qs = "?wx_fmt=" + fmt if re.fullmatch(r"[a-zA-Z0-9]{1,10}", fmt) else ""
        return f"https://{host}{url.path}{qs}"
    except ValueError:
        return ""


def timestamp(value: int | float | str | None) -> int:
    if value is None or value == "":
        return 0
    if isinstance(value, (int, float)) or value.isdecimal():
        seconds = int(value)
        if seconds > 10**11:
            seconds //= 1000
    else:
        try:
            date = datetime.fromisoformat(value)
        except ValueError:
            date = parsedate_to_datetime(value)
        if date.tzinfo is None:
            date = date.replace(tzinfo=SHANGHAI)
        seconds = int(date.timestamp())
    if not 0 <= seconds < 4_102_444_800:
        raise ValueError("invalid timestamp")
    return seconds


def date_string(stamp: int) -> str:
    return datetime.fromtimestamp(stamp, UTC).astimezone(SHANGHAI).isoformat() if stamp else ""


def item_id(link: str) -> str:
    """The message number alone is shared by every article sent together."""
    parts = urlsplit(link)
    fields = parse_qs(parts.query)
    if parts.path == "/s":
        return f"{fields['mid'][0]}_{fields['idx'][0]}"
    if parts.path == "/mp/appmsg/show":
        return f"{fields['appmsgid'][0]}_{fields['itemidx'][0]}"
    return ""


def rss_item_id(value: str, mp_id: str) -> str:
    """We-MP-RSS can prefix an aid with the publisher's numeric account ID."""
    match = re.fullmatch(r"([1-9][0-9]{4,18})-([0-9]{1,20}_[0-9]{1,20})", value)
    if not match:
        return ""
    if "MP_WXS_" + match[1] != mp_id:
        raise ValueError("article ID belongs to another account")
    return match[2]


def clean_body(value: str, mp_id: str) -> str:
    """Keep static article structure, approved images and article links only."""
    if (
        not value
        or not value.strip()
        or len(value.encode()) > MAX_CONTENT
        or re.fullmatch(r"https?://\S+", value.strip())
    ):
        return ""
    soup = BeautifulSoup(value, "html.parser")
    root = soup.select_one("#js_content, .rich_media_content") or soup.body or soup
    if soup.select_one("#js_pay_area, #js_pay_desc, .paywall"):
        return ""
    for comment in root.find_all(string=lambda s: isinstance(s, Comment)):
        comment.extract()
    for tag in root.select(
        "script,style,iframe,form,object,embed,svg,noscript,template,head,[hidden],[aria-hidden=true]"
    ):
        tag.decompose()
    for tag in root.select("[style]"):
        if tag.attrs and re.search(
            r"(?i)(?:display\s*:\s*none|visibility\s*:\s*hidden)", tag["style"]
        ):
            tag.decompose()
    for tag in root.find_all(True):
        if tag.name == "img":
            src = image_url(tag.get("data-src") or tag.get("src"))
            if not src:
                tag.decompose()
                continue
            tag.attrs = {"src": src, "alt": plain(text(tag.get("alt")))[:500]}
        elif tag.name == "a":
            try:
                tag.attrs = {"href": article_url(tag.get("href", ""), mp_id)}
            except ValueError:
                tag.unwrap()
        elif tag.name in {
            "p",
            "section",
            "div",
            "ol",
            "ul",
            "li",
            "br",
            "strong",
            "em",
            "i",
            "hr",
            "blockquote",
            "b",
            "pre",
            "code",
            "h1",
            "h2",
            "h3",
            "h4",
            "h5",
            "h6",
            "table",
            "thead",
            "tbody",
            "tr",
            "td",
            "th",
            "sup",
            "sub",
        }:
            tag.attrs = {}
        else:
            tag.unwrap()
    visible = root.get_text(" ", strip=True)
    if _UNSAFE_QUERY.search(visible) or (not visible and not root.find("img")):
        return ""
    if visible == "DELETED" or (
        len(visible) < 500 and "微信扫一扫可打开此内容" in visible and "使用完整服务" in visible
    ):
        return ""
    if len(visible) < 500 and any(
        marker in visible
        for marker in (
            "获取全文失败",
            "未知错误，请稍后再试",
            "你暂无权限查看此页面内容",
            "当前环境异常",
            "环境异常",
            "请完成验证",
            "该内容已被发布者删除",
            "此内容因违规无法查看",
            "该内容已被作者删除",
            "该内容已被删除",
            "访问过于频繁",
        )
    ):
        return ""
    return root.decode_contents().strip()


@dataclass(frozen=True)
class Post:
    mp_id: str
    url: str
    title: str
    published: int
    updated: int
    author: str = ""
    summary: str = ""
    cover: str = ""
    body: str = ""
    state: str = "available"
    aid: str = ""
    campus_url: str = ""
    gallery_size: int = 0
    albums: tuple[str, ...] = ()
    allow_undated: bool = field(default=False, compare=False, repr=False, kw_only=True)

    def __post_init__(self) -> None:
        account_id(self.mp_id)
        if self.state not in {"available", "deleted", "restricted"}:
            raise ValueError("invalid article state")
        for key in ("title", "author", "summary"):
            object.__setattr__(self, key, plain(getattr(self, key)))
        # Album IDs and nested upstream fields stay in the input archive.
        names = (plain(name) for name in self.albums)
        object.__setattr__(
            self,
            "albums",
            tuple(
                dict.fromkeys(
                    name for name in names if name and not re.search(r"https?://", name, re.I)
                )
            )
            if self.state == "available"
            else (),
        )
        if self.summary == self.title or re.fullmatch(r"https?://\S+", self.summary):
            object.__setattr__(self, "summary", "")
        if self.campus_url and not campus_reference(self.campus_url):
            raise ValueError("invalid campus reference")
        if self.state == "available" and (
            not self.title.strip()
            or (not self.published and not self.campus_url and not self.allow_undated)
        ):
            raise ValueError("missing article date or title")
        if self.state != "available":
            for key in ("title", "author", "summary", "cover", "body", "campus_url"):
                object.__setattr__(self, key, "")
            object.__setattr__(self, "gallery_size", 0)
        if not 0 <= self.gallery_size <= 1000 or (self.gallery_size and not self.body):
            raise ValueError("invalid gallery")
        object.__setattr__(self, "url", article_url(self.url, self.mp_id))
        expected = item_id(self.url)
        if self.aid and (
            not re.fullmatch(r"[0-9]{1,20}_[0-9]{1,20}", self.aid)
            or (expected and expected != self.aid)
        ):
            raise ValueError("invalid article identity")
        object.__setattr__(self, "aid", self.aid or expected)
        object.__setattr__(self, "cover", image_url(self.cover))
        object.__setattr__(self, "updated", max(self.published, self.updated))
