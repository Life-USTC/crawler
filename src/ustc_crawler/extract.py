from __future__ import annotations

import json
import logging
import re
import unicodedata
import warnings
from datetime import date, datetime, timedelta
from hashlib import sha256
from typing import Any, NamedTuple
from urllib.parse import parse_qsl, urlsplit

from bs4 import BeautifulSoup, NavigableString, Tag, XMLParsedAsHTMLWarning

from .adapters import adapter_for
from .adapters.base import is_hidden
from .canonicalize import document_asset_url, normalize_url, office_viewer_document_url, same_origin
from .markdown import (
    embedded_media,
    html_to_markdown,
    image_source_candidate,
    image_source_hash,
    image_source_urls,
    is_bwc_ueditor_spacer,
    is_legacy_ueditor_attachment_icon,
    is_vsb_undefined_image,
)
from .models import ArticleDocument, ImageRef, PageDocument
from .routing import SMILE_SOURCE_ID, is_smile_word_form

logger = logging.getLogger(__name__)

ZHC_SOURCE_ID = "supplemental-zhc"
_ZHC_LISTING_PATH = re.compile(r"/[a-z0-9_]+/list\.htm")
_ZHC_ARTICLE_PATH = re.compile(r"/20\d{2}/\d{4}/c\d+a\d+/page\.htm")
_ZHC_NON_CONTENT_TAGS = {"nav", "aside", "header", "footer", "template", "noscript"}
NSRL_SOURCE_ID = "unit-www-nsrl-ustc-edu-cn"
_NSRL_ARTICLE_PATH = re.compile(r"/20\d{2}/\d{4}/c\d+a\d+/page\.htm", re.I)
_ARTICLE_PAYLOAD_SELECTOR = (
    "a[href], img, picture, video, audio, source, iframe, object, embed, script, "
    "[pdfsrc], [swsrc], [vurl], [sudy-wp-src]"
)


class ZHCRollingListingItem(NamedTuple):
    day: date
    title: str


def zhc_rolling_listing_items(html: str, url: str) -> dict[str, ZHCRollingListingItem]:
    """Read the date and title inside a same-site ZHC channel's article link."""
    listing = urlsplit(normalize_url(url))
    if (
        listing.netloc != "zhc.ustc.edu.cn"
        or listing.query
        or not _ZHC_LISTING_PATH.fullmatch(listing.path)
    ):
        return {}
    items: dict[str, set[ZHCRollingListingItem]] = {}
    for row in _parse_html(html).select("div.list li.cle"):
        links = row.find_all("a", href=True)
        if len(links) != 1 or links[0].parent is not row:
            continue
        link = links[0]
        raw_href = str(link["href"])
        if re.search(r"[?\s#@\\]", raw_href):
            continue
        target = normalize_url(raw_href, url)
        article = urlsplit(target)
        stamp = link.select(":scope > div.fr.time")
        if (
            len(stamp) != 1
            or article.netloc != listing.netloc
            or article.query
            or not _ZHC_ARTICLE_PATH.fullmatch(article.path)
            or any(
                is_hidden(item) or item.name in _ZHC_NON_CONTENT_TAGS
                for item in (stamp[0], link, row, *row.parents)
            )
        ):
            continue
        value = stamp[0].get_text(strip=True)
        title = _text(
            " ".join(text.strip() for text in link.strings if stamp[0] not in text.parents)
        )
        if not title or not re.fullmatch(r"20\d{2}-\d{2}-\d{2}", value):
            continue
        try:
            day = date.fromisoformat(value)
        except ValueError:
            continue
        items.setdefault(target, set()).add(ZHCRollingListingItem(day, title))
    return {target: next(iter(entries)) for target, entries in items.items() if len(entries) == 1}


def zhc_rolling_detail_matches(
    html: str, article: ArticleDocument, item: ZHCRollingListingItem
) -> bool:
    """Corroborate a listing row in the ZHC detail's own title, date and body block."""
    soup = _parse_html(html)
    headings = soup.select("div.cont > div.title")
    if len(headings) != 1:
        return False
    heading = headings[0]
    container = heading.parent
    if not isinstance(container, Tag):
        return False
    titles = heading.select(":scope > span")
    dates = heading.select(":scope > p.time")
    bodies = container.select(":scope > div.text")
    if len(titles) != 1 or len(dates) != 1 or len(bodies) != 1:
        return False
    title, stamp, body = titles[0], dates[0], bodies[0]
    root = _content_root(soup, article.url)
    if (
        any(
            is_hidden(node) or node.name in _ZHC_NON_CONTENT_TAGS
            for node in (title, stamp, body, heading, *heading.parents)
        )
        or _text(title.get_text(" ", strip=True)) != item.title
        or not re.fullmatch(
            rf"发布时间\s*[:：]\s*{item.day.isoformat()}", stamp.get_text(" ", strip=True)
        )
        or (root is not body and not any(parent is body for parent in root.parents))
    ):
        return False
    if article.body_text.strip():
        return True
    # Some notices have no prose because the publisher puts the entire article
    # in the WebPlus PDF player. Require its public file in the extracted body.
    for player in root.select('span.wp_pdf_player[sudyplayer="wp_pdf_player"][pdfsrc]'):
        if any(
            is_hidden(node) or node.name in _ZHC_NON_CONTENT_TAGS
            for node in (player, *player.parents)
        ):
            continue
        raw = str(player["pdfsrc"]).strip()
        if re.search(r"[?#@\\\s<>]", raw):
            continue
        target = normalize_url(raw, article.url)
        path = urlsplit(target).path
        if (
            same_origin(target, article.url)
            and path.startswith("/_upload/article/files/")
            and path.lower().endswith(".pdf")
            and f"]({target})" in article.body_markdown
        ):
            return True
    return False


def _parse_html(html: str) -> BeautifulSoup:
    """Parse article HTML, muting only BeautifulSoup's XML-as-HTML warning.

    The suppression is scoped to the parse call; installing a process-wide
    filter at import time would hide the warning for every other consumer
    of the interpreter as well.
    """
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", XMLParsedAsHTMLWarning)
        return BeautifulSoup(html, "html.parser")


DATE_PATTERNS = (
    re.compile(
        r"(?P<y>20\d{2})[年./-](?P<m>\d{1,2})[月./-](?P<d>\d{1,2})日?(?:[ T](?P<h>\d{1,2}):(?P<mi>\d{2})(?::(?P<s>\d{2}))?)?"
    ),
    re.compile(
        r"(?P<y>20\d{2})(?P<m>\d{2})(?P<d>\d{2})(?:[ T](?P<h>\d{2})(?P<mi>\d{2})(?P<s>\d{2}))?"
    ),
)
# Match complete descriptions verified in each site's template. Preserve the
# publisher's spelling, including the missing first character on supercomputing.
SITE_DESCRIPTION_LABELS = {
    "careers": ("中国科学技术大学就业信息网",),
    "gradschool": ("中国科学技术大学研究生学院",),
    "graduate-admissions": ("中国科技大学研招在线网站",),
    "hospital": ("中国科学技术大学医院",),
    "network": ("中国科学技术大学",),
    "supercomputing": ("国科学技术大学",),
    "supplemental-bwc": ("中国科学技术大学保卫处",),
    "supplemental-finance": ("中国科学技术大学财务处",),
    "supplemental-gonghui": ("中国科学技术大学工会",),
    "supplemental-jgdw": ("中国科学技术大学机关党委",),
    "supplemental-lfn": (
        "以构建智能、弹性、高效和高可管理的未来网络为目标，在未来网络体系架构、"
        "关键技术与支撑性平台、产品研发和应用示范方面实现突破，形成在国际学术界和高端网络产业的核心竞争力，"
        "建设团队整齐、装备先进和管理科学的国际一流网络研究实验室",
    ),
    "supplemental-museum": ("中国科学技术大学博物馆",),
    "supplemental-po": ("中国科学技术大学党政办公室",),
    "supplemental-smile": (
        "中国科技大学心理健康教育与咨询中心是科大面向学生开展素质教育的一个重要基地。"
        "她以指导、帮助学生提高心理素质为宗旨，通过教学、研讨、测评、咨询等途径，"
        "促进学生形成“开朗乐群、自信悦己、静心明志、和谐发展”的健康观。",
    ),
    "supplemental-young": ("科大校团委",),
    "teaching": ("中国科学技术大学教务处主页",),
    "unit-auto-ustc-edu-cn": ("中国科学技术大学自动化系",),
    "unit-chem-ustc-edu-cn": ("中国科学技术大学",),
    "unit-env-ustc-edu-cn": ("学校描述",),
    "unit-iif-ustc-edu-cn": ("国际金融研究所",),
    "unit-leinao-ustc-edu-cn": (
        "2017年1月，国家发改委正式批复同意由中国科学技术大学作为承担单位，"
        "建设类脑智能技术及应用国家工程实验室。"
        "这是我国类脑智能领域迄今唯一国家级科研平台，居于全国领先地位。",
    ),
    "unit-math-ustc-edu-cn": ("中国科学技术大学",),
    "unit-mse-ustc-edu-cn": ("中国科学技术大学",),
    "unit-nelslip-ustc-edu-cn": ("智能语音，中国科学技术大学",),
    "unit-pmpi-ustc-edu-cn": ("精密机械与精密仪器系",),
    "unit-safetyse-ustc-edu-cn": ("学校中国科学技术大学描述",),
    "unit-som-ustc-edu-cn": (
        "中国科大管理学院创建于1995年，学院致力于培养具有创新思维、全球视野、社会责任的管理领袖和管理精英，"
        "为社会发展和经济建设做出贡献。2015获得AACSB认证---系全球首家按照AACSB最新标准获得认证"
        "和国内首家EDP（高层管理者培训与发展项目）获得认证的单位。",
    ),
    "unit-sppm-ustc-edu-cn": ("中国科学技术大学公共管理学院中文站",),
    "unit-sse-ustc-edu-cn": ("中国科学技术大学",),
    "unit-sz-ustc-edu-cn": ("中国科学技术大学,苏州高等研究院,",),
    "unit-ustc-bj-ustc-edu-cn": (
        "中国科学技术大学北京研究院（暨：北京中科研究院）成立于2017年，总占地面积两千余平，"
        "位于北京科技产业聚集的核心区域中关村软件园内，"
        "是中国科学技术大学联合北京中关村科技园区管理委员会在北京创办的一所高等科研研究机构。",
    ),
    "unit-www-hfnl-ustc-edu-cn": ("合肥微尺度物质科学国家研究中心",),
    "unit-www-nsrl-ustc-edu-cn": ("国家同步辐射实验室",),
    "welcome": ("USTC", "中国科大迎新管理"),
}
# A VSB template supplies one unrelated article as the fallback description
# on textless DJYSZW posts. Match the verified text without storing it here.
_DJYSZW_FALLBACK_DESCRIPTION_SHA256 = (
    "41f0dbbeb7fbed30f2cea3dcceb2584d346fc0605d45461539fcf1f0a1b9f6df"
)

REMOVE_TAGS = {"script", "style", "noscript", "template", "svg", "canvas", "iframe"}
CONTENT_SELECTORS = (
    "#Content",
    "#divContent",
    ".media-foucs",
    ".detail-content",
    ".wp_articlecontent",
    "#wp_articlecontent",
    "#SubPage",
    "#con_main",
    ".con_main",
    ".wl-detail",
    ".newsdetail_main",
    ".container_bg",
    ".central_text",
    ".newscont",
    ".inner-news-detail",
    ".wl-xueshu",
    ".cont .text",
    ".SubPage",
    ".news-detail-notes",
    ".articel-show-text",
    ".newscontent",
    ".newsNr",
    ".node__content",
    ".field--name-body",
    "article",
    "main",
    ".v_news_content",
    "#vsb_content",
    ".article-content",
    ".article_content",
    ".article-body",
    ".entry-content",
    ".post-content",
    ".page-content",
    ".confBodyBox",
    ".mainContent",
    ".conference-page",
    ".item-summary",
    ".contribution-description",
    ".contribution-content",
    ".paper-content",
    ".news_content",
    ".news-content",
    ".content",
    ".InfoBox",
    ".infobox",
    ".detail",
    ".article",
    "td.content",
    "td[class*='content']",
    "[class*='article']",
    "[class*='content']",
)
CONTENT_BOOSTS = {
    "#Content": 2200,
    "#divContent": 2200,
    ".media-foucs": 1800,
    ".detail-content": 1800,
    ".wp_articlecontent": 1800,
    "#wp_articlecontent": 1800,
    "#SubPage": 1500,
    "#con_main": 1600,
    ".con_main": 1600,
    ".wl-detail": 1800,
    ".newsdetail_main": 1800,
    ".container_bg": 1600,
    ".central_text": 1900,
    ".newscont": 1800,
    ".inner-news-detail": 1800,
    ".wl-xueshu": 1900,
    ".cont .text": 1800,
    ".SubPage": 1500,
    ".v_news_content": 2200,
    "#vsb_content": 2200,
    ".InfoBox": 1800,
    ".infobox": 1800,
    ".article-content": 850,
    ".article_content": 850,
    ".post-content": 800,
    ".page-content": 1800,
    ".confBodyBox": 1700,
    ".mainContent": 1600,
    ".conference-page": 1500,
    ".item-summary": 1500,
    ".contribution-description": 1900,
    ".contribution-content": 1900,
    ".paper-content": 1900,
    ".news-detail-notes": 1900,
    ".articel-show-text": 1800,
    ".newscontent": 1700,
    ".newsNr": 1700,
    ".node__content": 1600,
    ".field--name-body": 1600,
    "article": 700,
    "td.content": 500,
    "td[class*='content']": 450,
}
ARTICLE_PATH = re.compile(
    r"/(?:info|article|news|notice|notices|show_|view|detail|content)(?:[/?_.-]|$)", re.I
)
GENERIC_HEADINGS = {
    "首页",
    "新闻",
    "news",
    "news center",
    "news centre",
    "information",
    "information center",
    "新闻动态",
    "新闻速递",
    "热点新闻",
    "通知公告",
    "公告通知",
    "通知",
    "公告",
    "学院公告",
    "学术报告",
    "党建动态",
    "学工动态",
    "学院新闻",
    "综合新闻",
    "最新内容",
    "首页置顶",
    "最新消息",
    "位置栏目",
    "banner",
    "banner3",
    "banner信息",
    "影像",
    "faculty",
    "中国科学技术大学-研究生招生在线",
    # Column-name banners observed masquerading as article titles in the
    # wave-2 site audit (hospital / etcis / aga / spin).
    "医院新闻",
    "信息公告",
    "中心新闻",
    "图片新闻",
    "新闻通知",
    "new published paper",
    # hospital sidebar/banner h1s: the 科室 pages render the column name in
    # the sideMenu header (h1.tit) and an untouched template placeholder in
    # the SubBan banner, while the real title sits in the article h1 and the
    # document title.
    "科室设置",
    "测试栏目名称",
}

GENERIC_CATEGORIES = {
    "首页",
    "网站首页",
    "主页",
    "home",
    "index",
    "返回首页",
    "学院首页",
    "单位首页",
    "本站首页",
    "新闻",
    "news",
    "新闻中心",
    "news center",
    "news centre",
    "新闻动态",
    "新闻速递",
    "最新动态",
    "动态",
    "信息",
    "information",
    "info",
}

BREADCRUMB_SELECTORS = (
    ".breadcrumb",
    ".crumb",
    ".crumbs",
    ".navpath",
    ".location",
    ".n_position",
    ".breadcrumbs",
    ".breadCreamBar",
    ".inner-rposition",
    ".rpos-con",
    ".col_path",
    ".ert",
    "nav[aria-label='breadcrumb']",
    "nav[aria-label='Breadcrumb']",
    "[class*='breadcrumb']",
)


def _truncate_lead_title(value: str, limit: int = 160) -> str:
    """Cut an over-long lead-paragraph title at a word boundary.

    CJK prose has no spaces and keeps the plain length cut; English text is
    cut at the last space inside the limit so words are not severed.
    """
    if len(value) <= limit:
        return value
    cut = value[:limit]
    if " " in cut:
        candidate = cut.rsplit(" ", 1)[0]
        # Only take the word-boundary cut when it keeps a substantial
        # prefix; a lone early space would otherwise shrink the title to a
        # couple of words.
        if len(candidate) >= limit // 2:
            cut = candidate
    return cut.rstrip(" ,;，；")


def _is_column_banner_h1(node: Tag) -> bool:
    """Identify h1 elements that render a column name, not the post title.

    VSB templates put the column banner in a portlet h1 (``frag`` attribute
    or a ``span.Column_Name`` inside), and several templates wrap it in
    positioning containers such as ``.position-box`` / ``.wp_column`` /
    ``.wl-stitle``.
    """
    if node.has_attr("frag") or node.select_one(".Column_Name"):
        return True
    return (
        node.find_parent(class_=re.compile(r"position-box|wp_column|wl-stitle|Column_Name"))
        is not None
    )


def _is_generic_heading(value: str) -> bool:
    """Return whether a heading is a section label rather than a post title."""
    normalized = re.sub(r"\s+", " ", value).strip().casefold()
    return normalized in {item.casefold() for item in GENERIC_HEADINGS}


def _is_site_only_title(value: str) -> bool:
    """Return whether a document title names only the publishing site.

    A concrete ``<title>`` is normally safer than an arbitrary heading found
    inside the article body.  Keep the heading fallback for the small set of
    templates whose document title is only an institution or laboratory name.
    """

    normalized = re.sub(r"\s+", " ", value).strip(" -|｜").strip()
    if not normalized or _is_generic_heading(normalized):
        return True
    if len(normalized) <= 60 and re.fullmatch(
        r"(?:中国科学技术大学)?[^，。！？：:]{0,40}"
        r"(?:大学|学院|研究院|研究所|研究组|实验室|中心|新闻网|信息网|专题网|网站|官网)",
        normalized,
    ):
        return True
    return bool(
        len(normalized) <= 80
        and re.match(
            r"^(?:lab(?:oratory)?|school|college|department|institute|center|centre)\b",
            normalized,
            re.I,
        )
    )


def _is_generic_category(value: str) -> bool:
    """Return whether a breadcrumb/category segment is too generic to use."""
    normalized = re.sub(r"\s+", " ", value).strip().casefold()
    return normalized in {item.casefold() for item in GENERIC_CATEGORIES}


def _looks_like_article_url(url: str) -> bool:
    parts = urlsplit(url)
    path = parts.path
    query = parts.query.lower()
    if "attachment_id=" in query:
        return False
    if any(token in path.lower() for token in ("/attachment/", "/download/")):
        return False
    if re.search(
        r"/(?:info|article|show_|view|detail|content)(?:[/?_.-]|$)"
        r"|/20\d{2}/\d{4}/c\d+a\d+/"
        r"|/web/news/\d+"
        r"|/news_detail-\d+"
        r"|/newslists/news/"
        r"|/class_\d+/(?:news|post)/",
        path,
        re.I,
    ):
        return True
    if re.search(r"/(?:notice|news)/[^/]+/\d+\.(?:html?|aspx)$", path, re.I):
        return True
    if re.search(r"/(?:notice|news)/\d+\.(?:html?|aspx)$", path, re.I):
        return True
    if path.lower().endswith("/tzggcontent.jsp") and "urltype=news.newscontenturl" in query:
        return True
    return "announceid=" in query or "itemid=" in query


def parse_date(value: str | None) -> str:
    if not value:
        return ""
    text = re.sub(r"\s+", " ", str(value)).strip()
    for pattern in DATE_PATTERNS:
        match = pattern.search(text)
        while match:
            # Do not accept a partial match from an academic/business date
            # range such as ``2026.9-2027.1`` (which otherwise becomes
            # ``2026-09-20``).  A digit immediately after the match means the
            # regex stopped in the middle of a longer numeric token.
            after = text[match.end() : match.end() + 1]
            before = text[max(0, match.start() - 1) : match.start()]
            if not after.isdigit() and not before.isdigit():
                break
            match = pattern.search(text, match.start() + 1)
        if not match:
            continue
        groups = match.groupdict()
        try:
            date = datetime(
                int(groups["y"]),
                int(groups["m"]),
                int(groups["d"]),
                int(groups.get("h") or 0),
                int(groups.get("mi") or 0),
                int(groups.get("s") or 0),
            )
        except ValueError:
            continue
        return (
            date.isoformat(timespec="seconds")
            if any(groups.get(k) for k in ("h", "mi", "s"))
            else date.date().isoformat()
        )
    return ""


def _labeled_date(value: str) -> str:
    """Read a publication date only when the surrounding text labels it.

    A bare ``日期：`` label is accepted (VSB subsites use it), but only when
    it is not glued to a preceding word — event labels such as ``比赛日期``
    or ``活动日期`` describe the event, not the publication time.
    """
    match = re.search(
        r"(?:发布时间|发布日期|发布于|发稿时间|更新时间|(?<![一-鿿A-Za-z])日期"
        r"|(?:来源|消息来源)\s*[:：]?\s*时间)"
        r"\s*[:：]?\s*([^\n|｜]{0,40})",
        value,
    )
    return parse_date(match.group(1)) if match else ""


def _publish_labeled_date(value: str) -> str:
    """Like ``_labeled_date`` but restricted to publication labels.

    Used where the date competes with the URL-path date: an update-time
    label (``更新时间``) must never outrank the path date as the
    *publication* date.
    """
    match = re.search(
        r"(?:发布时间|发布日期|发布于|发稿时间|(?<![一-鿿A-Za-z])日期)"
        r"\s*[:：]?\s*([^\n|｜]{0,40})",
        value,
    )
    return parse_date(match.group(1)) if match else ""


def _trailing_body_date(value: str) -> str:
    """Read a date that appears unlabeled at the very end of the body text.

    Some USTC CMS templates (e.g. ``www.ustc.edu.cn``) place the publication
    date on the last line of the article without an explicit label. Only
    accept dates that are literally the final content so that event or
    deadline dates embedded elsewhere in the body are not mistaken for the
    publication time.
    """
    tail = value.strip()[-300:]
    match = re.search(r"(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日?\s*$", tail)
    if not match:
        return ""
    return parse_date(f"{match.group(1)}-{match.group(2)}-{match.group(3)}")


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (str, int, float)):
        return re.sub(r"\s+", " ", str(value)).strip()
    return ""


_BLOCK_TAGS = (
    "address",
    "article",
    "aside",
    "blockquote",
    "dd",
    "details",
    "div",
    "dl",
    "dt",
    "figcaption",
    "figure",
    "footer",
    "form",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "header",
    "hr",
    "li",
    "main",
    "nav",
    "ol",
    "p",
    "pre",
    "section",
    "table",
    "tr",
    "ul",
)


def _block_text(root: Tag) -> str:
    """Plain text broken at block boundaries instead of every inline tag.

    ``get_text("\\n")`` explodes Word-exported pages that wrap each text run
    in its own inline ``<span>``; joining at block level keeps paragraphs and
    phone numbers on one line.  Table rows (``tr``) count as block boundaries
    and their cells are padded below so adjacent ``td``/``th`` text does not
    glue together.

    This function mutates ``root`` in place (``br`` elements are replaced by
    newlines and cells gain a padding space).  Callers that still need the
    original markup must serialize it before calling, as ``extract_page``
    does for ``body_html``.
    """
    for br in root.find_all("br"):
        br.replace_with("\n")
    # Scripts kept for the markdown layer (vsb_pdf_image_data) would leak
    # their source into the text of an enclosing block; drop them here.
    # body_html is serialized before this runs, so they are not lost there.
    for script in root.find_all("script"):
        script.decompose()
    for cell in root.find_all(["td", "th"]):
        # Separate adjacent cells when a row is flattened with get_text("").
        cell.append(" ")
        if not cell.find(_BLOCK_TAGS):
            continue
        # A cell mixing bare text with block children would lose the bare
        # text below (only leaf block nodes are collected).  Lift each bare
        # text run into its own <p> so it survives (sppm/mpa Word exports
        # wrap whole articles in a single table cell).
        document = root
        while document.parent is not None:
            document = document.parent
        if not hasattr(document, "new_tag"):
            continue
        for child in list(cell.children):
            if isinstance(child, NavigableString) and str(child).strip():
                paragraph = document.new_tag("p")
                child.wrap(paragraph)
    lines: list[str] = []
    for node in root.find_all(_BLOCK_TAGS):
        if node.find(_BLOCK_TAGS):
            continue
        text = re.sub(r"[^\S\n]+", " ", node.get_text(""))
        lines.extend(line.strip() for line in text.split("\n") if line.strip())
    if not lines:
        return re.sub(r"\n{3,}", "\n\n", root.get_text("\n", strip=True)).strip()
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def _jsonld_values(soup: BeautifulSoup) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for script in soup.select("script[type='application/ld+json']"):
        try:
            parsed = json.loads(script.string or script.get_text())
        except (json.JSONDecodeError, TypeError):
            continue
        values = parsed if isinstance(parsed, list) else [parsed]
        queue = list(values)
        while queue:
            item = queue.pop(0)
            if isinstance(item, dict) and isinstance(item.get("@graph"), list):
                queue.extend(x for x in item["@graph"] if isinstance(x, dict))
            elif isinstance(item, dict):
                result.append(item)
    return result


def _first_meta(soup: BeautifulSoup, *names: str) -> str:
    for name in names:
        element = soup.find("meta", attrs={"name": name}) or soup.find(
            "meta", attrs={"property": name}
        )
        if element and element.get("content"):
            return _text(element["content"])
    return ""


_SOM_TRS_CSS_PARAGRAPH_SUMMARY = re.compile(
    r"^#TRS_AUTOADD_\d{13} P \{"
    r"(?=[A-Za-z0-9 .:;-]*(?:LINE-HEIGHT|MARGIN-(?:TOP|BOTTOM)|FONT-SIZE):)"
    r"[A-Za-z0-9 .:;-]+\.\.\.$"
)
_SOM_TRS_CSS_NO_SELECTOR_SUMMARY = re.compile(
    r"^#TRS_AUTOADD_\d{13} \{ LINE-HEIGHT: 1\.5; MARGIN-TOP\.\.\.$"
)


def _is_som_trs_css_summary(value: Any) -> bool:
    summary = _text(value)
    return len(summary) <= 80 and any(
        pattern.fullmatch(summary)
        for pattern in (_SOM_TRS_CSS_PARAGRAPH_SUMMARY, _SOM_TRS_CSS_NO_SELECTOR_SUMMARY)
    )


def _article_summary(
    soup: BeautifulSoup, source_id: str, description: Any, *, body_text: str
) -> str:
    explicit = _text(description)
    summary = explicit or _first_meta(soup, "description", "og:description")
    labels = SITE_DESCRIPTION_LABELS.get(source_id, ())
    if source_id == "unit-som-ustc-edu-cn" and _is_som_trs_css_summary(summary):
        labels += (summary,)
    if (
        source_id == "supplemental-djyszw"
        and not body_text
        and not explicit
        and sha256(summary.encode()).hexdigest() == _DJYSZW_FALLBACK_DESCRIPTION_SHA256
        and soup.select_one('form[name="_newscontent_fromname"] .v_news_content')
    ):
        labels += (summary,)
    if summary not in labels:
        return summary

    # SOM also leaves stale excerpts and test strings after its site
    # introduction. A replacement must be present in the selected body.
    som_body = (
        "".join(filter(str.isalnum, body_text)) if source_id == "unit-som-ustc-edu-cn" else None
    )

    # WebPlus often puts the article lead after the site description.
    # Keep ordinary descriptions ahead of Open Graph fallbacks.
    tags = (soup.head or soup).find_all("meta", content=True)
    for name in ("description", "og:description"):
        for tag in tags:
            if name not in (tag.get("name"), tag.get("property")):
                continue
            candidate = _text(tag["content"])
            if not candidate or candidate in labels:
                continue
            if som_body is not None:
                candidate_text = "".join(filter(str.isalnum, candidate))
                if not candidate_text or candidate_text not in som_body:
                    continue
            return candidate
    return ""


def _split_breadcrumb(text: str) -> list[str]:
    """Split breadcrumb text on common separators."""
    return [seg.strip() for seg in re.split(r"[>/»›\\|｜]", text) if seg.strip()]


def _category_from_breadcrumbs(soup: BeautifulSoup, *, source_id: str, title: str) -> str:
    """Extract the deepest meaningful segment from breadcrumb navigation."""
    for selector in BREADCRUMB_SELECTORS:
        node = soup.select_one(selector)
        if not node:
            continue
        segments: list[str] = []
        for child in node.find_all(["a", "span", "li"]):
            text = _text(child.get_text(" ", strip=True))
            if text:
                segments.append(text)
        if not segments:
            segments = _split_breadcrumb(_text(node.get_text(" ", strip=True)))
        meaningful = [seg for seg in segments if not _is_generic_category(seg)]
        if not meaningful:
            continue
        category = meaningful[-1]
        if source_id == "teaching" and category == title:
            # Teaching Affairs appends the title after its WordPress category links.
            # Even 信息 is a real leaf here. Its parent 通知新闻 can change the article type.
            links = node.select("a.taxonomy.category[href]")
            if links and _text(links[-1]["href"]):
                return _text(links[-1].get_text(" ", strip=True)) or category
        return category
    return ""


def _first_non_generic_section_heading(soup: BeautifulSoup, title: str) -> str:
    """Use the first section-label heading as a category hint.

    Section labels such as ``通知公告`` are too generic to be article titles,
    but they are exactly the kind of category label we want.  Skip only the
    most generic navigation labels and the article title itself.
    """
    for node in soup.find_all(["h1", "h2"]):
        text = _text(node.get_text(" ", strip=True))
        if text and text != title and not _is_generic_category(text):
            return text
    return ""


def _updated_at_from_time(soup: BeautifulSoup) -> str:
    """Find a <time> element that explicitly indicates modification time."""
    for time_node in soup.find_all("time"):
        datetime_attr = _text(time_node.get("datetime"))
        text = time_node.get_text(" ", strip=True)
        cls = " ".join(str(value) for value in time_node.get("class", []))
        node_id = str(time_node.get("id", ""))
        parent = time_node.find_parent()
        parent_text = parent.get_text(" ", strip=True) if parent else ""
        context = f"{cls} {node_id} {text} {parent_text}".casefold()
        modification_markers = ("update", "updated", "modified", "修改", "更新")
        if any(marker in context for marker in modification_markers):
            value = parse_date(datetime_attr) or parse_date(text)
            if value:
                return value
    return ""


def _author(value: Any) -> str:
    if isinstance(value, list):
        return ", ".join(filter(None, (_author(item) for item in value)))
    if isinstance(value, dict):
        return _text(value.get("name") or value.get("alternateName"))
    return _text(value)


def _label_value(value: str, labels: str) -> str:
    if not value:
        return ""
    # CMS metadata is often rendered as adjacent spans and ``get_text`` then
    # flattens the whole bar (or, for a few templates, the whole article) into
    # one line.  Stop at the next metadata label instead of consuming it and
    # everything that follows as the current value.
    stop_labels = (
        r"作者|发布者|文章作者|来源|消息来源|发布时间|发布日期|发布于|"
        r"发稿时间|更新时间|修改时间|点击(?:量|次数)?|浏览(?:量|次数)?|访问(?:量|次数)?"
    )
    match = re.search(
        rf"(?:{labels})\s*[:：]\s*(.*?)"
        rf"(?=\s*(?:{stop_labels})\s*[:：]|[|｜\n]|$)",
        value,
    )
    return _text(match.group(1)) if match else ""


def _clean_signature_value(value: str) -> str:
    """Clean an extracted signature value and reject obvious non-authors."""
    value = _text(value)
    value = re.split(
        r"\s*(?:发布时间|发布日期|更新时间|修改时间|点击(?:量|次数)?|浏览(?:量|次数)?|访问(?:量|次数)?)\s*[:：]",
        value,
        maxsplit=1,
    )[0].strip()
    if not value or len(value) < 2 or len(value) > 120:
        return ""
    # Reject raw URLs that were mistaken for a source value.
    if value.lower().startswith(("http://", "https://", "www.")):
        return ""
    # Strip common trailing role markers (e.g. ``蒋瑜香/文`` or ``刘军喜摄``).
    value = re.sub(r"(?:[/／][文图摄编]|摄|摄影)$", "", value).strip()
    if len(value) < 2:
        return ""
    # Reject values that contain role words without a real name.
    if re.search(r"^(通讯员|编辑|记者|作者)$", value):
        return ""
    # Reject bare date/time strings: an empty 作者： label followed by the
    # update timestamp flattens into a date "author" (jgdw).
    if re.fullmatch(
        r"20\d{2}[/\-.]\d{1,2}[/\-.]\d{1,2}(?:\s+\d{1,2}:\d{2}(?::\d{2})?)?",
        value,
    ):
        return ""
    # Reject acknowledgement fragments such as "研究/成果受…基金资助" that
    # the trailing 文/ rule can capture (oic).  A bare "/" alone is NOT
    # rejected: slash-joined co-authors ("张三/李四") are legitimate, and
    # the evidenced pollution is already covered by the 资助 pattern.
    if re.search(r"受[^，。；;]{0,30}资助", value):
        return ""
    return value


def _trailing_publication_attribution(body_text: str) -> dict[str, str]:
    """Extract reporter/source/editor signatures from the end of article body.

    Targets Chinese publication signatures commonly appended to reposted
    articles on ``news.ustc.edu.cn``, such as:

        记者：王敏 来源：中国科学报 2025-11-06 15:07
        来源：新华网
        文/张三
        编辑：李四
        （记者 黎静）

    Extraction is conservative: a clear label must be present, values stop at
    common delimiters, and only the trailing portion of the body is inspected.
    """
    if not body_text:
        return {"author": "", "reporter": "", "editor": "", "originalPublisher": ""}

    tail = body_text[-800:]
    # Characters that end a person/source name (quotes and brackets included).
    stop = r'（）()\[\]\n，,。；;|｜、："\'“”‘’「」『』《》\s'
    # Labels/dates/roles that terminate a preceding value.
    label_stop = r"(?:来源|记者|编辑|作者|文/|图片|摄影|摄像|日期|时间|http|www|原文|链接|发布|责任编辑|剪辑|审核|校对|素材|文章|通讯员|\d{4}|\d{1,2}:\d{2})"

    reporter = ""
    author = ""
    source = ""
    editor = ""

    # 1. Reporter with colon: 记者：XXX
    for match in re.finditer(
        rf"记者\s*[:：]\s*([^{stop}\d]+)(?=(?:{label_stop})|$|[{stop}])",
        tail,
    ):
        reporter = _clean_signature_value(match.group(1))

    # 2. Reporter without colon: 记者 XXX, 本报记者 XXX, 央视记者 XXX
    if not reporter:
        for match in re.finditer(
            rf"(?:本报|本网|本刊|本站|央视)?记者\s+([^{stop}\d]+)(?=(?:{label_stop})|$|[{stop}])",
            tail,
        ):
            reporter = _clean_signature_value(match.group(1))

    # 3. Author label: 作者：XXX
    if not author:
        for match in re.finditer(
            rf"作者\s*[:：]\s*([^{stop}\d]+)(?=(?:{label_stop})|$|[{stop}])",
            tail,
        ):
            author = _clean_signature_value(match.group(1))

    # 4. Writer label/slash: 文：XXX or 文/XXX (but not 论文/研究… funding
    # acknowledgements)
    if not author:
        for match in re.finditer(
            rf"(?<!论)文\s*[:：/]\s*([^{stop}\d]+)(?=(?:{label_stop})|$|[{stop}])",
            tail,
        ):
            author = _clean_signature_value(match.group(1))

    # 5. Editor: 编辑：XXX or 责任编辑：XXX
    for match in re.finditer(
        rf"(?:责任)?编辑\s*[:：]\s*([^{stop}\d]+)(?=(?:{label_stop})|$|[{stop}])",
        tail,
    ):
        editor = _clean_signature_value(match.group(1))

    # 6. Source: 来源：XXX (skip ``素材来源``/``文章来源``/``资金来源``;
    # prefer the last source)
    for match in re.finditer(
        rf"(?<!素材)(?<!文章)(?<!资金)来源\s*[:：]\s*([^{stop}\d]+)(?=(?:{label_stop})|$|[{stop}])",
        tail,
    ):
        source = _clean_signature_value(match.group(1))

    # 7. Parenthesized organization at the very end: （人力资源部）, （生命科学与医学部）
    # Only accept it when the content looks like an organization/unit name.
    org_keywords = (
        "部|院|系|所|室|中心|实验室|办公室|委员会|工会|团委|党委|党组|"
        "报|社|网|台|刊|杂志|出版社|通讯社|媒体"
    )
    for match in re.finditer(
        r"[（(]([^)）]{2,30})[）)]\s*$",
        tail.strip(),
    ):
        value = _clean_signature_value(match.group(1))
        if not source and value and re.search(org_keywords, value):
            source = value

    return {"author": author, "reporter": reporter, "editor": editor, "originalPublisher": source}


def _title_from_document(
    soup: BeautifulSoup,
    current: str,
    url: str = "",
    *,
    current_is_heading: bool = False,
) -> str:
    """Prefer a detail heading over a generic section heading.

    Several USTC WordPress templates put the section name in the first h1 and
    the real post title in a second h1 under ``article``.  Their OpenGraph
    title can repeat the section name, so inspect article/main headings and the
    document title before accepting a generic value.  Indico event subpages
    put the event name in the first heading and the public subpage title after
    a colon in the document title.
    """

    candidates: list[str] = []
    for node in soup.select(
        "article h1, article h2, article h3.title, main h1, main h2, main h3.title, .bt01"
    ):
        value = _text(node.get_text(" ", strip=True))
        if value and value not in candidates:
            candidates.append(value)
    document_title = _text(soup.title.get_text(" ", strip=True) if soup.title else "")
    # The university homepage publishes its OpenGraph title as
    # ``文章标题-中国科学技术大学``.  That metadata is otherwise concrete, so it
    # used to return before the document-title cleanup below and leak the site
    # name into every saved article title.
    site_suffix = re.compile(r"\s*[-－|｜]+\s*中国科学技术大学\s*$")
    current = site_suffix.sub("", current).strip()
    document_title = site_suffix.sub("", document_title).strip()
    labeled_date_suffix = re.compile(
        r"\s*(?:发表日期|发布日期|发布时间|更新日期|更新时间)[：:]?\s*"
        r"20\d{2}[年./-]\d{1,2}[月./-]\d{1,2}日?"
        r"(?:\s+\d{1,2}:\d{2}(?::\d{2})?)?\s*$"
    )
    current = labeled_date_suffix.sub("", current).strip()
    document_title = labeled_date_suffix.sub("", document_title).strip()
    if re.search(r"/event/\d+/(?:page|contributions)/", url, re.I):
        indico_title = document_title.split("·", 1)[0].strip()
        if ":" in indico_title:
            detail = _text(indico_title.rsplit(":", 1)[1])
            if detail and detail.casefold() != "overview":
                return detail
    if re.search(r"/event/\d+", url, re.I) and current and not _is_generic_heading(current):
        # Indico exposes the clean event name in OpenGraph metadata while its
        # document title appends dates, subpage labels, and product branding.
        return current
    if (
        current_is_heading
        and current
        and not _is_generic_heading(current)
        and not _is_site_only_title(current)
    ):
        # A detail heading is already more precise than a document title,
        # which often appends the institution name after a colon or dash.
        return current
    compact_suffix = re.fullmatch(
        r"(.{4,})\s*[-－|｜]+\s*(.{2,60})",
        document_title,
    )
    if compact_suffix and re.search(
        r"(?:大学|学院|研究院|研究所|实验室|中心|新闻中心|新闻网|信息网|专题网|"
        r"共享中心|办公室|委员会|主题教育|学习教育|"
        r"中国科学技术大学.{0,30}网|中国科大.{0,30}网)$",
        compact_suffix.group(2),
    ):
        prefix = _text(compact_suffix.group(1))
        if prefix and not _is_generic_heading(prefix):
            return prefix
    for value in reversed(candidates):
        if (
            not _is_generic_heading(value)
            and document_title.startswith(value)
            and document_title[len(value) :].lstrip().startswith((":", "：", "-", "－", "|", "｜"))
        ):
            return value
    if document_title and not _is_site_only_title(document_title):
        # Do this before considering generic ``article/main h2`` candidates.
        # Rich-text editors frequently put paragraphs inside h2 elements; the
        # old reverse-candidate search then promoted body prose to the title.
        return document_title
    for value in reversed(candidates):
        if not _is_generic_heading(value) and len(value) >= 4:
            return value
    if document_title:
        # Common separators distinguish the post title from the site name.
        for separator in (" | ", " - ", "｜"):
            if separator in document_title:
                value = _text(document_title.split(separator, 1)[0])
                if value and not _is_generic_heading(value):
                    return value
        if current and not _is_generic_heading(current) and not _is_site_only_title(current):
            return current
        # When the document title matches a concrete heading candidate (e.g. an
        # <h3 class="title"> inside the article), it is the real post title even
        # if it contains site/department words such as ``学院``.
        if document_title in candidates:
            return document_title
        site_markers = (
            "ustc",
            "university",
            "institute",
            "college",
            "school",
            "laboratory",
            "lab for",
            "中国科学技术大学",
            "学院",
            "研究院",
            "实验室",
        )
        if any(marker in document_title.casefold() for marker in site_markers):
            for node in soup.select("article p, main p, .entry-content p"):
                value = _text(node.get_text(" ", strip=True))
                if len(value) >= 20 and not _is_generic_heading(value):
                    return _truncate_lead_title(value)
        if not _is_generic_heading(document_title):
            return document_title
    # Some templates ship a placeholder title on every page (e.g. spin's
    # "NEW PUBLISHED PAPER") while the real paper title leads the body in a
    # <strong> run.  Only reached when every title source above was generic.
    for node in soup.select(
        "article strong, main strong, .entry-content strong, "
        ".wp_articlecontent strong, .v_news_content strong"
    ):
        value = _text(node.get_text(" ", strip=True))
        if 8 <= len(value) <= 160 and not _is_generic_heading(value):
            return value
    # A few lightweight WordPress-style sites omit the post title entirely
    # and leave only a generic ``News`` heading.  The lead paragraph is still
    # a better searchable label than the section name in that case.
    for node in soup.select("article p, main p, .entry-content p"):
        value = _text(node.get_text(" ", strip=True))
        if len(value) >= 20 and not _is_generic_heading(value):
            return _truncate_lead_title(value)
    return current


def _date_from_url(url: str) -> str:
    path = urlsplit(url).path
    match = re.search(r"/(20\d{2})/(\d{2})(\d{2})(?:/|$)", path)
    if match:
        return parse_date(f"{match.group(1)}-{match.group(2)}-{match.group(3)}")
    match = re.search(r"(20\d{2})[-_](\d{2})[-_](\d{2})", path)
    if not match:
        return ""
    return parse_date(f"{match.group(1)}-{match.group(2)}-{match.group(3)}")


def _is_main_column_aside(node: Tag) -> bool:
    """Identify asides that render the main column rather than chrome.

    Ghost-style themes (bigdata) put the article itself inside an
    ``<aside class="... sidebar">`` column, and the same theme renders the
    whole listing table (dozens of article outlinks) in that aside on index
    pages.  An aside wrapping an ``<article>`` or a substantial link list is
    content, not a sidebar.
    """
    return node.find("article") is not None or len(node.find_all("a", href=True)) >= 8


def _is_vsb_section_landing(soup: BeautifulSoup, url: str) -> bool:
    """Identify VSB section landing pages that reuse the single-article shell.

    mcip renders every column （研究成果/论文， 实验室成员/教师， 招生&招聘 …)
    with the same ``.wp_single`` / ``.wp_articlecontent`` shell that #89 uses
    to recognize single-article list.htm pages, so the section landings were
    saved as articles titled by the column name.  The navigation markup
    separates the two: a section landing is the target of a top-nav entry
    (.wp_nav) or of a single-level column item (``li class="column-N"``),
    while genuine articles sit one level deeper (``column-N-M``).
    """
    page_url = normalize_url(url)
    if not page_url:
        return False

    def targets_page(href: object) -> bool:
        target = normalize_url(str(href), url)
        return bool(target) and target == page_url

    for anchor in soup.select(".wp_nav a[href]"):
        if targets_page(anchor["href"]):
            return True
    for item in soup.select(".wp_listcolumn li[class]"):
        classes = [str(value) for value in item.get("class", [])]
        if not any(re.fullmatch(r"column-\d+", value) for value in classes):
            continue
        anchor = item.find("a", href=True)
        if anchor is not None and targets_page(anchor["href"]):
            return True
    return False


def _is_shell_container(node: Tag) -> bool:
    if node.name in {"header", "footer", "nav"}:
        return True
    if node.name == "aside":
        return not _is_main_column_aside(node)
    markers = [str(node.get("id", "")), *(str(value) for value in node.get("class", []))]
    if any(
        marker.strip().casefold()
        in {
            "header",
            "mainnav",
            "nnav",
            "navpull",
            "mainleft",
            "ntit",
            "local",
            "infotit",
            "arti_metas",
            "arti_publisher",
            "arti_update",
            "arti_views",
            "newsbtn",
            "wpartfuns",
            "wp_artfuns",
            "wp_art_adjoin",
        }
        for marker in markers
    ):
        return True
    return any(
        re.search(
            r"(?:^|[-_])(?:foot(?:er)?|bottom|copyright|friendlinks?|friendlylinks?)(?:$|[-_])",
            marker,
            re.IGNORECASE,
        )
        for marker in markers
    )


def _content_root(soup: BeautifulSoup, base_url: str) -> Tag:
    candidates: list[tuple[int, Tag]] = []
    for selector in CONTENT_SELECTORS:
        for node in soup.select(selector):
            # Some legacy CMS templates keep the article markup in a hidden
            # ``#divContent`` node and reveal it with JavaScript after load.
            # It is still the authoritative server-rendered article body.
            hidden_content = selector == "#divContent"
            if (not hidden_content and is_hidden(node)) or any(
                is_hidden(parent) for parent in node.parents
            ):
                continue
            if _is_shell_container(node) or any(
                _is_shell_container(parent) for parent in node.parents if isinstance(parent, Tag)
            ):
                continue
            clone_text = node.get_text(" ", strip=True)
            # Timetables, profiles, and similar pages can legitimately have a
            # short or image-only body. A strongly named article container is
            # still authoritative; discarding it makes the <body> fallback
            # import navigation, footer text, and decorative site images.
            has_image = any(
                image.get("data-src")
                or image.get("data-original")
                or image.get("data-lazy-src")
                or image.get("src")
                or image.get("srcset")
                for image in node.find_all("img")
            )
            has_embedded_document = bool(
                node.select_one(
                    "[pdfsrc], [swsrc], [vurl]:not(img), [sudy-wp-src], video[src], audio[src], source[src]"
                )
            ) or any(
                "showVsb" in script.get_text(" ", strip=True)
                or "vsb_pdf_image_data" in script.get_text(" ", strip=True)
                for script in node.find_all("script")
            )
            authoritative_content = (
                CONTENT_BOOSTS.get(selector, 0) >= 1500
                or node.name == "article"
                or (selector in CONTENT_BOOSTS and has_image)
            ) and (
                len(clone_text) >= 2
                or has_image
                or has_embedded_document
                or any(embedded_media(node, base_url))
                or selector == ".cont .text"
                or selector == ".InfoBox"
                or selector == ".infobox"
                or selector == ".newsNr"
            )
            if len(clone_text) < 40 and not authoritative_content:
                continue
            links = len(node.select("a"))
            score = len(clone_text) - min(links * 20, len(clone_text) // 2)
            score += CONTENT_BOOSTS.get(selector, 0)
            if node.name == "article":
                score += 250
            if node.name == "main":
                score += 100
            candidates.append((score, node))
    # A malformed legacy VisualSiteBuilder template closes its nominal
    # ``td.content`` before emitting the real article in the following table
    # row.  Recognize that exact empty-placeholder shape so the generic body
    # fallback does not absorb the site's navigation and footer.
    for placeholder in soup.select("td.content"):
        if placeholder.get_text(" ", strip=True) or not placeholder.select_one(
            "#vsb_content, .v_news_content, .wp_articlecontent"
        ):
            continue
        row = placeholder.find_parent("tr")
        sibling = row.find_next_sibling("tr") if row else None
        content_cell = sibling.find("td") if sibling else None
        if content_cell and len(content_cell.get_text(" ", strip=True)) >= 40:
            candidates.append((2100 + len(content_cell.get_text(" ", strip=True)), content_cell))
    # The oldest graduate-admissions template wraps the title and article in
    # a plain table whose only stable marker is the ``td.bt01`` title cell.
    for title_cell in soup.select("td.bt01"):
        table = title_cell.find_parent("table")
        if table and len(table.get_text(" ", strip=True)) >= 40:
            candidates.append((2050 + len(table.get_text(" ", strip=True)), table))
    if candidates:
        return max(candidates, key=lambda pair: pair[0])[1]
    return soup.body or soup


def _empty_nsrl_read_area(soup: BeautifulSoup, url: str, source_id: str) -> Tag | None:
    """Return the empty VSB reading area on a known NSRL detail shell.

    NSRL can retain its simple-news portlets after the article's reading area
    has been emptied. Those page-wide recommendations must not become a
    fallback article; any text, link, media, or embedded payload in the reader
    keeps the normal extraction path.
    """
    if source_id != NSRL_SOURCE_ID:
        return None
    try:
        parts = urlsplit(normalize_url(url))
    except ValueError:
        return None
    if parts.hostname != "www.nsrl.ustc.edu.cn" or not _NSRL_ARTICLE_PATH.fullmatch(parts.path):
        return None
    if not any(
        (heading := widget.select_one(".tt, .tt1")) is not None
        and heading.get_text(" ", strip=True) == "最新推荐"
        and widget.select_one(".news_text") is not None
        and widget.select_one(".more a[href]") is not None
        for widget in soup.select('[portletmode="simpleNews"]')
    ):
        return None

    readers = soup.select(".entry .read")
    if len(readers) != 1:
        return None
    reader = readers[0]
    if reader.get_text(" ", strip=True) or reader.select_one(_ARTICLE_PAYLOAD_SELECTOR):
        return None
    entry = reader.find_parent(class_="entry")
    if (
        entry is None
        or entry.get_text(" ", strip=True)
        or entry.select_one(_ARTICLE_PAYLOAD_SELECTOR)
    ):
        return None
    # A separately emitted VSB content block is still authoritative even if
    # the conventional .entry .read wrapper is empty.
    for content in soup.select(".wp_articlecontent, #wp_articlecontent"):
        if content.get_text(" ", strip=True) or content.select_one(_ARTICLE_PAYLOAD_SELECTOR):
            return None
    return reader


def _article_attachment_footer(node: Tag, base_url: str) -> bool:
    # Some WebPlus articles put the application forms in a Bootstrap card
    # footer directly inside the article. The generic footer rule removes
    # them from both the Markdown and the subsequent link discovery pass.
    parent = node.parent
    if node.name != "div" or "card-footer" not in node.get("class", []) or not parent:
        return False
    if parent.get("id") != "wp_articlecontent" and "wp_articlecontent" not in parent.get(
        "class", []
    ):
        return False
    return any(
        document_asset_url(normalize_url(str(anchor["href"]), base_url))
        for anchor in node.find_all("a", href=True)
    )


def _vsb_downloads(soup: BeautifulSoup, root: Tag, base_url: str) -> Tag | None:
    """Keep the article form's separate attachment list, without its scripts or counters."""
    if "v_news_content" not in root.get("class", []):
        return None
    form = root.find_parent("form", attrs={"name": "_newscontent_fromname"})
    if not form or len(form.select(".v_news_content")) != 1:
        return None

    seen = {normalize_url(str(a["href"]), base_url) for a in root.select("a[href]")}
    listing = soup.new_tag("ul")
    for node in form.select("p > ul > li > a[href]"):
        # The list and article share a container. Ignore later sidebar widgets.
        wrapper = node.find_parent("p")
        if (
            wrapper is None
            or not any(wrapper.parent is ancestor for ancestor in root.parents)
            or node.find_previous(class_="v_news_content") is not root
        ):
            continue
        if (
            node.has_attr("onclick")
            or node.find(True)
            or any(is_hidden(item) or _is_shell_container(item) for item in (node, *node.parents))
        ):
            continue
        # VSB emits a root-relative download route with three fixed fields.
        # Keep it as a reader link even when a verification page gates the file.
        raw = str(node["href"]).strip()
        if len(raw) > 256 or not raw.startswith("/system/_content/download.jsp?") or "#" in raw:
            continue
        fields = parse_qsl(urlsplit(raw).query, keep_blank_values=True)
        params = dict(fields)
        if (
            len(fields) != 3
            or params.get("urltype") != "news.DownloadAttachUrl"
            or not re.fullmatch(r"[0-9]+", params.get("owner", ""))
            or not re.fullmatch(r"[0-9]+", params.get("wbfileid", ""))
        ):
            continue
        url = normalize_url(raw, base_url)
        name = _text(node.get_text())
        if (
            not url
            or url in seen
            or not re.fullmatch(r".{1,180}\.(?:docx?|xlsx?|pptx?|pdf|wps|zip|rar)", name, re.I)
        ):
            continue
        link = soup.new_tag("a", href=url)
        link.string = name
        item = soup.new_tag("li")
        item.append(link)
        listing.append(item)
        seen.add(url)
    if not listing.contents:
        return None
    label = soup.new_tag("p")
    label.string = "原站附件"
    section = soup.new_tag("div")
    section.extend([label, listing])
    return section


VSB_APPENDIX_TITLES = "vsbAppendixTitles"
VSB_APPENDIX_ORDER = "vsbAppendixOrder"
_VSB_APPENDIX_PATH = re.compile(
    r"/__local/[0-9a-f]/[0-9a-f]{2}/[0-9a-f]{2}/"
    r"[0-9a-f]{27}_[0-9a-f]{8}_[0-9a-f]+\.(docx?|xlsx?|pptx?|pdf|zip|rar)",
    re.I,
)
_VSB_APPENDIX_FILENAME = re.compile(
    r"([\w +\-()（）【】《》，、]{1,60})\.(docx?|xlsx?|pptx?|pdf|zip|rar)", re.I
)


def vsb_appendix_url(value: str, base_url: str) -> str:
    """Identify the exact same-origin static download emitted by this VSB template."""
    if len(value) > 256 or re.search(r"[\s\\<>\"'@#]", value):
        return ""
    try:
        parts = urlsplit(value)
    except ValueError:
        return ""
    if (parts.scheme or parts.netloc) and (
        parts.scheme not in {"http", "https"} or not parts.netloc
    ):
        return ""
    path = _VSB_APPENDIX_PATH.fullmatch(parts.path)
    if not path or parts.query != "e=." + path[1].lower():
        return ""
    url = normalize_url(value, base_url)
    return url if url and same_origin(url, normalize_url(base_url)) else ""


def vsb_appendix_title(url: str, value: str) -> str | None:
    """Keep a publisher's literal filename when it describes the same file type."""
    label = unicodedata.normalize("NFC", value.strip())
    match = _VSB_APPENDIX_FILENAME.fullmatch(label)
    if not match or not urlsplit(url).path.lower().endswith("." + match[2].lower()):
        return None
    stem = match[1].strip()
    if (
        not any(char.isalpha() for char in stem)
        or re.search(r"[a-fA-F0-9]{12}", stem)
        or re.fullmatch(
            r"(?:附件|下载|点击下载|文件|download) *[0-9]*|con|prn|aux|nul|com\d|lpt\d", stem, re.I
        )
    ):
        return None
    return label


def _vsb_appendix_metadata(soup: BeautifulSoup, root: Tag, base_url: str) -> dict[str, Any]:
    """Capture appendix names and preserve the order of a complete, unambiguous list."""
    parent = root.parent
    if (
        "v_news_content" not in root.get("class", [])
        or not isinstance(parent, Tag)
        or parent.get("id") != "vsb_content"
        or "yyy" not in parent.get("class", [])
    ):
        return {}
    form = root.find_parent("form", attrs={"name": "_newscontent_fromname"})
    if (
        form is None
        or soup.find_all("form", attrs={"name": "_newscontent_fromname"}, limit=2) != [form]
        or form.select(".v_news_content") != [root]
    ):
        return {}

    titles: dict[str, set[str]] = {}
    urls: list[str] = []
    complete = True
    for node in root.find_next_siblings():
        if "appendix" not in node.get("class", []):
            if node.select_one(".appendix"):
                complete = False
            continue
        if (
            node.name != "a"
            or node.get("class") != ["appendix"]
            or set(node.attrs) != {"href", "class"}
            or node.find(True)
            or any(
                is_hidden(item)
                or _is_shell_container(item)
                or item.name in {"template", "noscript"}
                for item in (node, *node.parents)
            )
        ):
            complete = False
            continue
        target = vsb_appendix_url(str(node["href"]), base_url)
        if target and (title := vsb_appendix_title(target, node.get_text())):
            titles.setdefault(target, set()).add(title)
            urls.append(target)
        else:
            complete = False

    if not titles:
        return {}
    metadata: dict[str, Any] = {
        VSB_APPENDIX_TITLES: {url: sorted(names) for url, names in titles.items()},
    }
    if complete and len(urls) == len(titles) and len(urls) >= 2:
        metadata[VSB_APPENDIX_ORDER] = urls
    return metadata


def _vsb_video_url(script: Tag, base_url: str) -> str:
    """Recognize a same-site VSB player without interpreting its JavaScript."""
    raw = str(script.get("vurl") or "").strip()
    if not raw or (
        script.get("name") != "_videourl"
        and not re.search(r"\bshowVsbVideo\s*\(", script.get_text())
    ):
        return ""
    if script.find_parent("a") or not (
        script.find_parent(class_="v_news_content") or script.find_parent(id="vsb_content")
    ):
        return ""
    if re.search(r'[\s\\<>"@]', raw):
        return ""
    target = normalize_url(raw, base_url)
    if not target:
        return ""
    parts = urlsplit(target)
    origin = urlsplit(normalize_url(base_url))
    if (parts.scheme, parts.netloc) != (origin.scheme, origin.netloc):
        return ""
    return target if parts.path.lower().endswith((".mp4", ".webm")) else ""


def _clean_root(root: Tag, base_url: str) -> None:
    for node in reversed(root.find_all(True)):
        if is_hidden(node):
            node.decompose()
    for node in root.find_all(REMOVE_TAGS):
        if node.name == "script" and (url := _vsb_video_url(node, base_url)):
            # Keep only the inert marker consumed by Markdown's player converter.
            node.replace_with(Tag(name="span", attrs={"vurl": url}))
            continue
        if node.name == "script" and "vsb_pdf_image_data" in node.get_text():
            # "看图" pages carry the whole article as an image list in this
            # script; html_to_markdown turns it into <img> tags, so it must
            # survive into body_html.
            continue
        node.decompose()
    for node in root.find_all(["header", "footer", "nav", "aside"]):
        # Keep an aside that wraps the article or the listing link table
        # (Ghost-style main column).
        if node.name == "aside" and _is_main_column_aside(node):
            continue
        node.decompose()
    # Metadata bars that share the chosen content container on several
    # templates: page-head 发布时间/点击率 rows (sjc inner-news-hd, nsti /
    # bioinspired wl-post, smile weix_time) and share/visit widgets (sppm).
    # Their dates are read from date_node before cleaning, so removing them
    # here only keeps them out of the body.
    for node in root.select(
        ".inner-news-hd, .wl-post, .weix_time, .social-share, .share_tt, .WP_VisitCount"
    ):
        node.decompose()
    for node in root.select(", ".join(BREADCRUMB_SELECTORS)):
        node.decompose()
    # A few table-era templates put an unclassified breadcrumb table inside
    # the otherwise correct article container. Restrict this fallback to a
    # compact, media-free table so real tabular article content is preserved.
    for node in root.find_all(["table", "tr", "div", "span", "p"]):
        value = _text(node.get_text(" ", strip=True))
        if (
            len(value) <= 120
            and re.match(r"^(?:您的当前位置|当前位置|您现在的位置)\s*[:：]?", value)
            and not node.select_one("img, [pdfsrc], [swsrc]")
        ):
            node.decompose()
    # Broken legacy table markup can make BeautifulSoup nest the site's footer
    # inside an otherwise authoritative article container. Remove a compact
    # block carrying the filing/copyright signature before extracting text and
    # images; class names on these old footers are not consistent.
    for node in reversed(root.find_all(["div", "td", "section"])):
        value = _text(node.get_text(" ", strip=True))
        if len(value) <= 600 and (
            "皖ICP备" in value
            or ("Copyright 中国科学技术大学" in value and "All Rights Reserved" in value)
        ):
            node.decompose()
    for node in reversed(root.find_all(True)):
        if _is_shell_container(node) and not _article_attachment_footer(node, base_url):
            node.decompose()


def _remove_repeated_title(root: Tag, title: str) -> None:
    """Remove a title node already rendered separately by the detail page."""

    if not title:
        return
    for node in root.select(
        "h1, h2, h3, h4, h5, .article-title, .arti_title, .post-title, "
        ".entry-title, .detail_title, .newstitle, .wl-detail-title, td.bt01, .center_titlea"
    ):
        if node is not root and _text(node.get_text(" ", strip=True)) == title:
            node.decompose()


def _image_refs(root: Tag, page_url: str) -> list[ImageRef]:
    result: list[ImageRef] = []
    seen: set[str] = set()
    for image in root.find_all("img"):
        if is_legacy_ueditor_attachment_icon(image, page_url) or is_bwc_ueditor_spacer(
            image, page_url
        ):
            continue
        url = normalize_url(image_source_candidate(image), page_url)
        if not url or url in seen:
            continue
        seen.add(url)
        caption = ""
        parent = image.find_parent("figure")
        if parent:
            caption = _text(
                parent.find("figcaption").get_text(" ", strip=True)
                if parent.find("figcaption")
                else ""
            )
        alt = _text(image.get("alt"))
        title = _text(image.get("title"))
        if is_vsb_undefined_image(image):
            alt = title = ""
        result.append(
            ImageRef(
                url=url,
                alt=alt,
                title=title,
                caption=caption,
            )
        )
    return result


def _image_source_map(images: list[ImageRef]) -> dict[str, str]:
    """Build the source registry consumed while rendering article Markdown."""

    return {image_source_hash(image.url): image.url for image in images if image.url}


def _visual_sitebuilder_player_urls(
    soup: BeautifulSoup, page_url: str
) -> tuple[list[str], list[str]]:
    """Extract media hidden in VisualSiteBuilder video/PDF player scripts."""

    urls: list[str] = []
    images: list[str] = []
    seen: set[str] = set()
    for script in soup.find_all("script"):
        value = script.get_text(" ", strip=True)
        if "showVsb" not in value and "vsb_pdf_image_data" not in value:
            continue
        for match in re.finditer(
            r"[\"']([^\"']+\.(?:pdf|mp4|webm|jpe?g|png|gif|webp)(?:\?[^\"']*)?)[\"']",
            value,
            re.IGNORECASE,
        ):
            target = normalize_url(match.group(1), page_url)
            if not target or target in seen:
                continue
            seen.add(target)
            urls.append(target)
            if re.search(r"\.(?:jpe?g|png|gif|webp)$", urlsplit(target).path, re.IGNORECASE):
                images.append(target)
    return urls, images


def smile_word_form_urls(body_html: str, source_page_url: str) -> set[str]:
    """Get literal Word form links from the visible counseling-center article body."""

    if urlsplit(source_page_url).hostname != "smile.ustc.edu.cn":
        return set()
    root = _parse_html(body_html)
    return {
        normalize_url(str(anchor["href"]))
        for anchor in root.find_all("a", href=True)
        if is_smile_word_form(str(anchor["href"]), allow_http=True)
        and not anchor.find_parent(("nav", "aside", "header", "footer", "form", "template"))
        and not is_hidden(anchor)
        and not any(is_hidden(parent) for parent in anchor.parents)
    }


def article_document_urls(
    article: ArticleDocument,
    candidates: set[str],
    *,
    page_html: str = "",
    allow_smile_word_forms: bool = False,
) -> set[str]:
    """Keep links in the extracted article, excluding page-wide menus and sidebars."""
    if not candidates:
        return set()
    base = article.source_page_url or article.url
    root = _parse_html(article.body_html)
    word_forms = {url for url in candidates if is_smile_word_form(url)}
    explicit_forms = (
        smile_word_form_urls(article.body_html, base)
        if word_forms and allow_smile_word_forms and article.source_id == SMILE_SOURCE_ID
        else set()
    )
    candidates = candidates - word_forms
    urls = set()
    for node in root.find_all(True):
        for key in ("href", "pdfsrc", "swsrc", "vurl", "sudy-wp-src", "src"):
            if value := node.get(key):
                urls.add(normalize_url(str(value), base))
                if (
                    key == "href"
                    and node.name == "a"
                    and (target := office_viewer_document_url(str(value)))
                ):
                    urls.add(target)
        if onclick := node.get("onclick"):
            match = re.search(r"""window\.open\(\s*(['"])([^'"]+)\1""", str(onclick))
            if match:
                urls.add(normalize_url(match.group(2), base))
    # The VSB PDF viewer stores its document in a script. Some templates
    # render the download list immediately after the extracted body or
    # remove the video player script while cleaning the article.
    player_urls, previews = _visual_sitebuilder_player_urls(root, base)
    urls.update(set(player_urls).difference(previews))
    if page_html and not candidates.issubset(urls):
        page = _parse_html(page_html)
        for node in page.select(
            "a.appendix[href], .v_news_content script[vurl], .v_news_content a[href], "
            ".wp_articlecontent a[href], #wp_articlecontent a[href]"
        ):
            if node.find_parent(["nav", "aside", "header", "footer"]):
                continue
            value = str(node.get("href") or node.get("vurl"))
            urls.add(normalize_url(value, base))
            if node.name == "a" and (target := office_viewer_document_url(value)):
                urls.add(target)
    return (word_forms & explicit_forms) | {
        url for url in candidates if url in urls or f"]({url})" in article.body_markdown
    }


def _news_topic_header(soup: BeautifulSoup, url: str) -> tuple[Tag | None, str]:
    """Recognize USTC News topic pages without trusting dates in the article body."""
    parts = urlsplit(url)
    if parts.hostname != "news.ustc.edu.cn" or not re.fullmatch(
        r"/[\w-]+/info/[0-9]+/[0-9]+\.htm", parts.path, re.ASCII
    ):
        return None, ""

    headers = soup.select(".art-tit.cont-tit")
    if len(headers) != 1 or soup.title is None:
        return None, ""
    header = headers[0]
    body = header.find_next_sibling()
    if (
        not body
        or body.name != "div"
        or "art-body" not in body.get("class", [])
        or not body.select_one(".v_news_content")
        or any(is_hidden(node) for node in (body, header, *header.parents))
    ):
        return None, ""

    headings = header.find_all("h3", recursive=False)
    bylines = header.find_all("p", recursive=False)
    if len(headings) != 1 or len(bylines) != 1:
        return None, ""
    heading, byline = headings[0], bylines[0]
    if (
        is_hidden(heading)
        or is_hidden(byline)
        or any(is_hidden(node) for node in heading.find_all(True))
    ):
        return None, ""

    def compact(node: Tag) -> str:
        return re.sub(r"[\s\ufeff]+", "", node.get_text())

    title = compact(heading)
    document_title = compact(soup.title)
    if not title or not (document_title == title or document_title.startswith(title + "-")):
        return None, ""

    labels = [
        span
        for span in byline.find_all("span", recursive=False)
        if re.match(r"^(?:发布日期|发布时间|日期)\s*[:：]", span.get_text(strip=True))
    ]
    if len(labels) != 1 or is_hidden(labels[0]) or labels[0].find(True):
        return None, ""
    match = re.fullmatch(
        r"(?:发布日期|发布时间|日期)\s*[:：]\s*([0-9]{4}-[0-9]{2}-[0-9]{2})",
        labels[0].get_text(strip=True),
    )
    date = parse_date(match[1]) if match else ""
    if not date:
        return None, ""

    # Some topic editors put a whole lead paragraph inside an otherwise
    # empty h1. Keep it in the body, out of both the headline and category.
    lead = body.select_one(".v_news_content > h1:first-child > p.vsbcontent_start")
    if lead and compact(lead) != title and not lead.parent.attrs and len(lead.parent.contents) == 1:
        lead.parent.unwrap()
    return heading, date


def extract_page(
    url: str, html: str, content_type: str = "text/html", source_id: str = ""
) -> PageDocument:
    soup = _parse_html(html)
    canonical = _first_meta(soup, "og:url")
    canonical = normalize_url(canonical, url) if canonical else normalize_url(url)
    link = soup.find("link", rel=lambda value: value and "canonical" in value)
    if link and link.get("href"):
        canonical = normalize_url(link["href"], url) or canonical
    topic_heading, topic_date = _news_topic_header(soup, url) if source_id == "news" else (None, "")
    detail_heading = topic_heading or soup.select_one(
        ".arti_title, .zkd-title, .articel-show-title, #articel-show-title .n-f-10, "
        ".c-f-30.c-lh-36.n-text-center.n-f-bold, "
        ".News-detail-title, .notice_title, "
        ".article-title, .post-title, .entry-title, .page_title, .detail_title, "
        ".newstitle, .wl-detail-title, .content_title, #Title, "
        ".person-title, .titles, .show01 h5, .center_titlea, .page-header h1, .biaoti_top h1, "
        ".biaoti_top h2, .biaoti_top h3, .bt01, .wl-nrytitle h1, .detail-header h1"
    )
    title = _text(detail_heading.get_text(" ", strip=True)) if detail_heading else ""
    if topic_heading:
        title = title.replace("\ufeff", "").strip()
    title_is_heading = bool(title)
    title_node: Tag | None = detail_heading if title else None
    title = title or _first_meta(soup, "og:title", "twitter:title")
    if not title:
        # Skip VSB column-banner h1s (portlet windows, breadcrumb boxes);
        # they carry the column name, not the article title.
        heading = next(
            (
                node
                for node in soup.find_all("h1")
                if _text(node.get_text(" ", strip=True)) and not _is_column_banner_h1(node)
            ),
            None,
        )
        title = _text(heading.get_text(" ", strip=True) if heading else "")
        title_is_heading = bool(title)
        title_node = heading if title else None
    if not title and soup.title:
        title = _text(soup.title.get_text(" ", strip=True))
    if not title:
        h2s = [
            node for node in soup.find_all("h2") if len(_text(node.get_text(" ", strip=True))) >= 4
        ]
        heading = max(h2s, key=lambda node: len(node.get_text(" ", strip=True)), default=None)
        title = _text(heading.get_text(" ", strip=True) if heading else "")
        title_is_heading = bool(title)
    title = _title_from_document(soup, title, url, current_is_heading=title_is_heading)
    metadata = _jsonld_values(soup)
    article_ld = next(
        (
            item
            for item in metadata
            if any(
                t in {"Article", "NewsArticle", "Report"}
                for t in (
                    item.get("@type")
                    if isinstance(item.get("@type"), list)
                    else [item.get("@type")]
                )
            )
        ),
        {},
    )
    date_node = soup.select_one(
        ".media-foucs .date, .detail-content .date, .arti_metas, .ins-res, .detail-info, "
        ".inner-news-hd, .wl-post, .weix_time, .news-top-p, "
        "#time, .time, .notice_time, .post-meta-side, .post-meta-print, .info-bar, time"
    )
    detail_url = _looks_like_article_url(url)
    detail_date = bool(
        date_node
        and (
            detail_url
            or date_node.get("id") == "time"
            or any(
                token in " ".join(date_node.get("class", []))
                for token in ("detail", "arti_metas", "ins-res", "notice_time", "post-meta")
            )
        )
    )
    path_published = _date_from_url(url)

    def _trust_future_date(value: str, source: str) -> str:
        """Return the date only if it is not an implausible future publication date.

        Event/deadline/effective dates (e.g. ``2026年8月30日试运行`` in a bus
        schedule title) are often placed in the same DOM nodes used for
        publication dates.  Future dates are only trustworthy when they come
        from explicit publication metadata: URL path, JSON-LD, meta tags, or
        a labeled ``发布时间`` string.
        """
        if not value:
            return ""
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return value
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=datetime.now().astimezone().tzinfo)
        if parsed <= datetime.now().astimezone() + timedelta(days=1):
            return value
        if source in {"path", "jsonld", "meta", "labeled"}:
            return value
        return ""

    # An explicit publication label on the page outranks the URL path date:
    # on VSB sites the path date is the page rebuild/migration date, while
    # the labeled 发布时间 is the real publication date (sjc, bioinspired).
    explicit_published = ""
    value = parse_date(_text(article_ld.get("datePublished")))
    explicit_published = _trust_future_date(value, "jsonld")
    if not explicit_published:
        value = parse_date(
            _first_meta(soup, "article:published_time", "date", "publishdate", "publishTime")
        )
        explicit_published = _trust_future_date(value, "meta")
    if not explicit_published and topic_date:
        explicit_published = _trust_future_date(topic_date, "labeled")
    if not explicit_published and detail_date:
        explicit_published = _trust_future_date(
            _publish_labeled_date(date_node.get_text(" ", strip=True)), "labeled"
        )
    labeled_publication_date = explicit_published
    if not explicit_published:
        explicit_published = path_published
    if not explicit_published and detail_date:
        date_text_value = date_node.get_text(" ", strip=True)
        labeled = _labeled_date(date_text_value)
        if labeled:
            explicit_published = _trust_future_date(labeled, "labeled")
        else:
            # October-CMS-style <time> elements carry the date only in the
            # datetime attribute; its text may be an English rendering.
            explicit_published = _trust_future_date(
                parse_date(str(date_node.get("datetime") or "")) or parse_date(date_text_value),
                "unlabeled",
            )
    if not explicit_published and title_node is not None:
        # Some CMS templates (journal) render 发布时间 in a classless div
        # next to the title, outside every semantic date selector.  Search
        # the title's parent block for a publication-labeled date.
        block = title_node.find_parent(["div", "section", "td", "header"])
        if block is not None:
            explicit_published = _trust_future_date(
                _publish_labeled_date(block.get_text(" ", strip=True)), "labeled"
            )
            labeled_publication_date = explicit_published
    published = explicit_published
    date_text = date_node.get_text(" ", strip=True) if date_node else ""
    updated = (
        parse_date(_text(article_ld.get("dateModified")))
        or parse_date(_first_meta(soup, "article:modified_time", "lastmod", "modified"))
        or _updated_at_from_time(soup)
        or parse_date(_label_value(date_text, r"更新时间|修改时间"))
    )
    root = _content_root(soup, url)
    empty_nsrl_read = _empty_nsrl_read_area(soup, url, source_id)
    if empty_nsrl_read is not None:
        root = empty_nsrl_read
    root_is_fallback = root is soup.body or root is soup
    # VSB puts player metadata on ordinary images too. Their real sources
    # are handled by image extraction, never as embedded documents.
    embedded_documents: list[str] = []
    for node in soup.select(
        "[pdfsrc], [swsrc], [vurl]:not(img), [sudy-wp-src], video[src], audio[src], source[src]"
    ):
        for attribute in ("pdfsrc", "swsrc", "vurl", "sudy-wp-src", "src"):
            target = normalize_url(str(node.get(attribute) or ""), url)
            if target and target not in embedded_documents:
                embedded_documents.append(target)
    player_urls, player_images = _visual_sitebuilder_player_urls(soup, url)
    for target in player_urls:
        if target not in embedded_documents:
            embedded_documents.append(target)
    category = (
        _text(article_ld.get("articleSection"))
        or _first_meta(soup, "article:section", "category")
        or _category_from_breadcrumbs(soup, source_id=source_id, title=title)
        or _first_non_generic_section_heading(soup, title)
    )
    _clean_root(root, url)
    for _, target in embedded_media(root, url):
        if target not in embedded_documents:
            embedded_documents.append(target)
    _remove_repeated_title(root, title)
    if not title:
        # Some legacy USTC templates leave the title element and detail h1 as
        # whitespace while placing the real heading in the first bold lead
        # paragraph.  Recover that short lead without promoting long prose or
        # navigation text to a title.
        for selector in ("h1", "h2", "h3", "p strong", "p b", "p"):
            for node in root.select(selector):
                value = _text(node.get_text(" ", strip=True))
                if 8 <= len(value) <= 160 and not _is_generic_heading(value):
                    title = value
                    break
            if title:
                break
    body_html = str(root)
    body_text = _block_text(root)
    fallback_has_substantive_paragraph = any(
        len(_text(node.get_text(" ", strip=True))) >= 20 for node in root.find_all("p")
    )
    attribution = _trailing_publication_attribution(body_text)
    metadata_source = _clean_signature_value(_label_value(date_text, r"来源"))
    keywords_meta = _first_meta(soup, "keywords")
    if metadata_source and not (
        len(metadata_source) >= 4 and keywords_meta and metadata_source in keywords_meta
    ):
        attribution["originalPublisher"] = metadata_source
    author = _clean_signature_value(_author(article_ld.get("author"))) or _clean_signature_value(
        _first_meta(soup, "author", "article:author")
    )
    if not author:
        # Signature heuristics (meta-bar label / trailing body signature) can
        # pick up the site slogan when a template stuffs it into 文章来源.
        # A long value that is literally part of the keywords meta is the
        # slogan, not a byline (qybx 文章来源：全院办校所系结合).  Length-gated
        # so short legitimate unit names are spared, and deliberately NOT
        # applied to jsonld/meta authors above — those are explicit metadata
        # where a long organization name is a legitimate byline.
        author = (
            _clean_signature_value(_label_value(date_text, r"作者|发布者|文章作者"))
            or attribution["author"]
            or attribution["reporter"]
        )
        keywords_meta = _first_meta(soup, "keywords")
        if author and len(author) >= 4 and keywords_meta and author in keywords_meta:
            author = ""
    summary = _article_summary(soup, source_id, article_ld.get("description"), body_text=body_text)
    images = [] if empty_nsrl_read is not None else _image_refs(root, url)
    known_images = {image.url for image in images}
    for target in image_source_urls(body_html, base_url=url):
        if target not in known_images:
            known_images.add(target)
            images.append(ImageRef(url=target))
    if empty_nsrl_read is None:
        for target in player_images:
            if target not in known_images:
                known_images.add(target)
                images.append(ImageRef(url=target))
    for image in images:
        image.article_url = canonical or url
    links = []
    link_dates: dict[str, str] = {}
    seen_links: set[str] = set()
    for anchor in soup.find_all("a", href=True):
        raw_href = str(anchor["href"])
        # A few legacy USTC templates incorrectly nest a complete <a> element
        # inside the outer href attribute. Recover the inner URL instead of
        # turning the whole markup fragment into a bogus 404 target.
        nested_href = re.search(
            r"<a\b[^>]*\bhref\s*=\s*(['\"])(.*?)\1", raw_href, flags=re.IGNORECASE
        )
        if nested_href:
            raw_href = nested_href.group(2)
        if document := office_viewer_document_url(raw_href):
            embedded_documents.append(document)
        target = normalize_url(raw_href, url)
        if target and target not in seen_links:
            seen_links.add(target)
            links.append(target)
            # Publication dates on listings normally sit beside the anchor.
            # Never infer a hint solely from the anchor text: titles commonly
            # contain event, deadline, or effective dates (for example a bus
            # timetable's trial-operation date), which are not publication
            # dates.
            anchor_text = _text(anchor.get_text(" ", strip=True))
            hint = ""
            contexts = [anchor.parent, anchor.find_parent(["li", "tr"])]
            for context in filter(None, contexts):
                context_text = _text(context.get_text(" ", strip=True))
                surrounding_text = context_text.replace(anchor_text, "", 1).strip()
                hint = _labeled_date(context_text) or parse_date(surrounding_text)
                if hint:
                    break
            if hint:
                link_dates[target] = hint
    # Some CMS templates (yz column pages) navigate with
    # onclick="window.open('...')" on list items instead of <a href>; those
    # targets are the listing's only outlinks to article pages.
    for node in soup.select("[onclick]"):
        onclick = str(node.get("onclick") or "")
        match = re.search(r"window\.open\(\s*(['\"])([^'\"]+)\1", onclick)
        if not match:
            continue
        target = normalize_url(match.group(2), url)
        if target and target not in seen_links:
            seen_links.add(target)
            links.append(target)
    for target in embedded_documents:
        if target not in seen_links:
            seen_links.add(target)
            links.append(target)
    attachment_shell = (
        "attachment_id=" in urlsplit(url).query.lower()
        or "/attachment/" in urlsplit(url).path.lower()
    )
    indico_detail = bool(re.search(r"/event/\d+/(?:page|contributions)/", url, re.I))
    listing_url = bool(
        re.search(r"/(?:list|index)(?:[-_]?\d+)?(?:/|\.[^/?]+)?$", urlsplit(url).path, re.I)
    )
    # mcip (a VSB variant) publishes each news item as a single-article
    # column page at */list.htm: the page carries a detail title and a full
    # article body instead of a link list.  The article shell is either the
    # classic .arti_title detail header or the VSB single-article column
    # container (.wp_single / #wp_column_article, the shape of most mcip
    # pages).  Requiring a container keeps true listings (no article shell)
    # excluded.  Photo-album posts (毕业留念, 活动图集) carry an image-only
    # body, so images stand in for the minimum text length.  Section landing
    # pages (论文/教师/招生&招聘 …) reuse the same shell for column content,
    # so pages the navigation itself links to as a section are excluded too.
    single_article_listing_url = bool(
        listing_url
        and (soup.select_one(".arti_title") or soup.select_one(".wp_single, #wp_column_article"))
        and soup.select_one(".wp_articlecontent")
        and (len(body_text) > 180 or images)
        and not _is_vsb_section_landing(soup, url)
    )
    if single_article_listing_url:
        listing_url = False
    is_article = (
        bool(
            article_ld
            or explicit_published
            or detail_url
            or indico_detail
            or single_article_listing_url
        )
        and not attachment_shell
        and not listing_url
    )
    if not is_article:
        article_tags = soup.find_all("article")
        is_article = (
            len(article_tags) == 1
            and len(body_text) > 180
            and not attachment_shell
            and not listing_url
        )
    if empty_nsrl_read is not None:
        # Keep the page's links available for discovery, but never turn its
        # surrounding recommendation portlet into a content record.
        is_article = False
    metadata_only = body_text.replace(title, "", 1) if title else body_text
    metadata_only = re.sub(
        r"(?:发布时间|阅读次数|浏览次数|上一篇|下一篇|上一条|下一条|来源|作者)\s*[:：]?",
        "",
        metadata_only,
    )
    metadata_only = re.sub(r"[\s\d|:/：.\-\ue000-\uf8ff]+", "", metadata_only)
    if is_article and not images and not embedded_documents and body_text and not metadata_only:
        is_article = False
    if is_article and root_is_fallback and not fallback_has_substantive_paragraph:
        is_article = False
    if is_article and root_is_fallback and _is_generic_heading(title):
        is_article = False
    if (
        is_article
        and not body_text
        and not embedded_documents
        and title.casefold() in {"banner", "banner3", "banner信息"}
    ):
        is_article = False
    # Some legacy CMS detail URLs return a titled but completely empty HTML
    # shell (the actual page is gone or rendered only by an unavailable
    # client-side request). Keep the raw page and its links, but do not emit a
    # misleading article record with no text or images.
    if is_article and not body_text and not images and not embedded_documents:
        is_article = False
    if is_article and not published:
        # Do not mistake an event/deadline date in a title or the first
        # paragraph for publication time.  Unlabelled body dates are only
        # meaningful as publication dates when a nearby label says so, or
        # when they are the very last content of the article (a common
        # pattern on www.ustc.edu.cn detail pages).
        published = _labeled_date(body_text[:3000])
        if not published:
            published = _labeled_date(body_text[-1500:])
        if not published:
            published = _trailing_body_date(body_text)
    # The ingestion protocol requires a non-empty title.  A few image-only
    # legacy pages expose a publication date and a media element but no title
    # at all; retaining them as articles would create records that cannot be
    # synchronized and are impossible to identify in the public UI.
    if is_article and not title.strip():
        is_article = False
    article = None
    if is_article:
        # The selected body has already been converted to text in place.
        # Serialize the sibling list independently to preserve the original markup.
        if appendix := _vsb_downloads(soup, root, url):
            body_html += str(appendix)
            body_text = (body_text + "\n" + _block_text(appendix)).strip()
        article = ArticleDocument(
            url=canonical or url,
            source_id=source_id,
            title=title,
            author=author,
            published_at=published,
            updated_at=updated,
            category=category,
            summary=summary,
            body_html=body_html,
            body_text=body_text,
            body_markdown=html_to_markdown(
                body_html,
                base_url=url,
                image_sources=_image_source_map(images),
                strict_image_sources=True,
            ),
            extraction_method="jsonld+meta+heuristic",
            source_page_url=url,
            raw_metadata={
                "jsonld": metadata,
                "attribution": attribution,
            },
            images=images,
        )
        article.raw_metadata.update(_vsb_appendix_metadata(soup, root, url))
    adapter = adapter_for(source_id, url)
    if adapter is not None:
        try:
            fields = adapter.extract(url, html)
        except Exception:
            # A broken adapter must not lose the page: keep the generic
            # result, but make the failure visible in logs and raw_metadata.
            logger.warning("adapter %s failed on %s", adapter.name, url, exc_info=True)
            fields = None
            if article is not None:
                article.raw_metadata["adapter_error"] = adapter.name
        if fields is not None and fields.title.strip():
            adapter_root = _parse_html(fields.body_html)
            adapter_images = _image_refs(adapter_root, url)
            adapter_image_urls = {image.url for image in adapter_images}
            generic_images_by_url = {image.url: image for image in images}
            for target in image_source_urls(fields.body_html, base_url=url):
                if target in adapter_image_urls:
                    continue
                adapter_images.append(generic_images_by_url.get(target, ImageRef(url=target)))
                adapter_image_urls.add(target)
            # Player previews are discovered from scripts in the full page;
            # retain those only when the adapter body also carries them so
            # the source registry stays aligned with rendered Markdown.
            image_urls = {image.url for image in adapter_images}
            for image in images:
                if image.url in image_urls or image.url not in fields.body_html:
                    continue
                adapter_images.append(image)
                image_urls.add(image.url)
            images_for_article = adapter_images or images
            for image in images_for_article:
                image.article_url = canonical or url
            body_text = _block_text(adapter_root)
            article = ArticleDocument(
                url=canonical or url,
                source_id=source_id,
                title=fields.title,
                # Fields an adapter leaves empty fall back to the generic
                # jsonld/meta extraction instead of being wiped out.
                author=fields.author or author,
                published_at=fields.published_at or published,
                updated_at=updated,
                category=fields.category or category,
                summary=fields.summary or summary,
                body_html=fields.body_html,
                body_text=body_text,
                body_markdown=html_to_markdown(
                    fields.body_html,
                    base_url=url,
                    image_sources=_image_source_map(images_for_article),
                    strict_image_sources=True,
                ),
                extraction_method=f"adapter:{adapter.name}",
                source_page_url=url,
                raw_metadata={
                    "jsonld": metadata,
                    "attribution": attribution,
                },
                images=images_for_article,
            )
    return PageDocument(
        requested_url=url,
        final_url=url,
        status=200,
        content_type=content_type,
        fetched_at=datetime.now().astimezone().isoformat(timespec="seconds"),
        title=title,
        canonical_url=canonical,
        html=html,
        links=links,
        images=images,
        link_dates=link_dates,
        article=article,
        explicit_published_at=labeled_publication_date,
    )
