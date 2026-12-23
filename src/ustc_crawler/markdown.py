"""Convert extracted article body HTML to clean Markdown."""

from __future__ import annotations

import hashlib
import html as html_module
import ipaddress
import re
from collections.abc import Iterable, Iterator, Mapping
from posixpath import splitext
from string import punctuation
from unicodedata import category
from urllib.parse import quote, unquote, urljoin, urlsplit

from bs4 import BeautifulSoup, Comment, NavigableString, Tag
from markdown_it import MarkdownIt
from markdownify import MarkdownConverter

from .adapters.base import is_hidden
from .canonicalize import document_asset_url, normalize_url, same_origin

# Site-chrome blocks that leak into extracted body HTML across the VSB/Joomla
# CMS family: share buttons, visit counters, metadata bars, pagers, and
# footer friend-link modules.
_NOISE_SELECTORS = (
    ".social-share",
    ".share_tt",
    ".WP_VisitCount",
    ".wl-post",
    ".weix_time",
    "ul.pagenav",
    ".pagination",
    ".linkstitle",
    ".bottomlinks",
)

# FCKeditor-era articles store markup as escaped text (``&lt;IMG ...&gt;``),
# often without the closing ``&gt;`` — the text runs into the next real tag.
# Restore it only when the page carries several such tags so prose that
# legitimately shows an escaped tag example stays untouched.
_ESCAPED_TAG = re.compile(
    r"&lt;(/?(?:img|table|tr|td|th|p|br)\b[^<>]*?)(?:&gt;|(?=<)|$)",
    re.IGNORECASE | re.DOTALL,
)
_ESCAPED_TAG_TRIGGER = re.compile(r"&lt;(?:img|table|p|br)\b", re.IGNORECASE)
_ESCAPED_TAG_THRESHOLD = 3

# WCM/FCKeditor exports sometimes close an image element before writing the
# rest of its legacy attributes.  The browser treats this tail as text, so it
# appears after an otherwise valid image in the extracted article.
_WCM_IMAGE_RESIDUE_ATTRS = frozenset(
    {"_fcksavedurl", "oldsrc", "filename", "width", "height", "border", "align"}
)
_WCM_IMAGE_RESIDUE_MARKERS = frozenset({"_fcksavedurl", "oldsrc"})
_WCM_IMAGE_RESIDUE_RE = re.compile(r"(?:_fcksavedurl|oldsrc)\s*=", re.I)
_WCM_BROKEN_ANCHOR_START = re.compile(r"<\s*a(?=\s)", re.I)
_WCM_BROKEN_ANCHOR_ATTR = re.compile(
    r"""\s*(?P<name>href|target|oldsrc)\s*=\s*(?P<quote>["'])(?P<value>[^<>]*?)(?P=quote)""",
    re.I | re.S,
)
_WCM_NESTED_CITATION_ATTR = re.compile(r"""_fcksavedurl\s*=\s*(["'])(.*?)\1""", re.I | re.S)
_WCM_CHSI_IMAGE_SRC = re.compile(r"W[0-9]{21}\.do\?method=downFile&id=([0-9]+)", re.IGNORECASE)
_WCM_CHSI_IMAGE_SAVED = re.compile(
    r"https?://(?i:yz\.chsi\.com\.cn)/news/file\.do\?method=downFile&id=([0-9]+)"
)
_WCM_PDF_TITLE = re.compile(r"《[^《》]+》")
_WCM_UPLOAD_IMAGE_PATH = re.compile(r"/_upload/article/.+\.(?:jpe?g|png|gif|webp)$", re.I)
_WCM_WEBPIC_IMAGE_PATH = re.compile(r"/webpic/.+\.(?:jpe?g|png|gif|webp)$", re.I)
_WCM_MIGRATED_PHOTO = re.compile(
    r"/_upload/article/(?:[a-f0-9]{2}/){3}[a-f0-9]{28}/(W0[0-9]{20}\.jpg)"
)
_WCM_YOUTH_PHOTO = re.compile(r"https?://young\.ustc\.edu\.cn/pic/[a-f0-9]{32}/[0-9]{10}\.jpg")
_WCM_DOWNLOAD_ICON_FIELDS = {"<a", "a", "border", "href", "needdownload", "oldsrc", "src", "target"}
_WCM_DOWNLOAD_ICON_PATH = re.compile(
    r"/_upload/article/(?P<kind>files|images)/(?P<directory>[a-f0-9]{2}/[a-f0-9]{2}/[a-f0-9]{28})/"
    r"W0[0-9]{20}\.(?P<suffix>gif|pdf|doc|ppt)",
    re.I,
)
_WCM_DOWNLOAD_ICON_TITLE = re.compile(r"([\w()（）《》【】、，。—·-]{1,120})\.(pdf|doc|ppt)<", re.I)

# ``sudyfile-attr="{'title':'...'}"`` carries the media's display name.
_SUDYFILE_TITLE = re.compile(r"'title'\s*:\s*'([^']*)'")

# VisualSiteBuilder embeds the real media URL in element attributes while the
# player itself renders via JavaScript, so the container converts to nothing.
_PLAYER_URL_ATTRS = (
    ("sudy-wp-src", "视频"),
    ("pdfsrc", "附件"),
    ("swsrc", "附件"),
    ("vurl", "视频"),
)

_HEADING_TAGS = re.compile(r"^h[1-6]$")
_BOLD_TAGS = {"b", "strong"}
_VERBATIM_TAGS = {"code", "kbd", "pre", "samp", "textarea"}
_TRANSPARENT_INLINE = {"font", "span", "st1:chsdate"}
_TEXT_BLOCKS = {"blockquote", "div", "li", "p", "td", "th"} | {f"h{i}" for i in range(1, 7)}
_BARE_LINK = re.compile(r"https?\s*[:：]|(?<![a-z\d])www\s*[.。]|@\s*[a-z\d.-]+", re.I)
_HAN_CHARACTER = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\U00020000-\U000323af]")
_EDITOR_BOLD_NUMBER = re.compile(r"[0-9]{1,4}(?:[.-][0-9]{1,4})*[.、）]?")
_BOLD_LAYOUT_STYLE = re.compile(
    r"\b(?:content|direction|display|line-break|visibility|white-space)\s*:", re.I
)
_TABLE_FOOTNOTE_MARKS = {"*", "**", "†", "‡", "¥", "■", "□"}
_TABLE_FOOTNOTE_DELIMITERS = re.compile(r"[!\\`\[\]<>|$^~]|\+\+|==")
_ISOLATED_NUMERIC_CITATION = re.compile(r"(?<![!\[\](])\[[0-9]+\](?![\]():]|\s*\[)")
_TABLE_FOOTNOTE_PROTECTED = _VERBATIM_TAGS | {
    "a",
    "del",
    "em",
    "i",
    "math",
    "mjx-container",
    "s",
    "strike",
    "sub",
    "sup",
}

# Residue line left after a visit counter/share widget is stripped, e.g.
# ``2026-07-06 | 查看:`` — only dates, separators, and counter vocabulary.
_COUNTER_LINE = re.compile(r"^[\s\d|｜:：/.\-]*(查看|访问次数|分享至)?[\s\d|｜:：/.\-次]*$")

_VSB_PDF_IMAGE = re.compile(
    r"[\"']([^\"']+\.(?:jpe?g|png|gif|webp)(?:\?[^\"']*)?)[\"']", re.IGNORECASE
)
_VSB_RASTER_SUFFIXES = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"}
_UEDITOR_ATTACHMENT_ICON = re.compile(
    r"/ueditor/dialogs/attachment/filetypeimages/icon_(?P<kind>doc|pdf|rar|xls)\.gif$", re.I
)
_UEDITOR_ICON_SUFFIXES = {
    "doc": frozenset({".doc", ".docx"}),
    "pdf": frozenset({".pdf"}),
    "rar": frozenset({".rar"}),
    "xls": frozenset({".xls", ".xlsx"}),
}
_UEDITOR_ATTACHMENT_PREFIXES = {
    "附件",
    "附件:",
    "附件：",
    "下载",
    "下载:",
    "下载：",
    "文件",
    "文件:",
    "文件：",
}
# Some viewers have only the original PDF. Accept the literal viewer call,
# never expressions, commented examples or other URLs from the script.
_VSB_PDF_ONLY = re.compile(
    r"\s*var\s+vsb_pdf_image_data\s*=\s*\[\s*\]\s*;\s*showVsbpdfIframe\s*\(\s*"
    r"""(["'])(?P<url>[^"'\\\s<>@]+)\1"""
    r"""(?:\s*,\s*(?:"[^"\\]*"|'[^'\\]*'))*\s*,\s*vsb_pdf_image_data\s*\)\s*;?\s*"""
)

IMAGE_PROXY_PREFIX = "/api/publications/images/"
_LOCAL_IMAGE = re.compile(rf"^{IMAGE_PROXY_PREFIX}[0-9a-f]{{64}}$")
_IMAGE_ALT_CONVERTER = MarkdownConverter(escape_misc=True)
_MARKDOWN_PARSER = MarkdownIt("commonmark")


def image_source_hash(url: str) -> str:
    """Return the stable local-image identity for an absolute source URL."""

    return hashlib.sha256(url.encode("utf-8")).hexdigest().lower()


def local_image_url(url: str) -> str:
    """Return the root-relative public proxy path for one source URL."""

    return f"{IMAGE_PROXY_PREFIX}{image_source_hash(url)}"


def image_source_candidate(image: Tag) -> str:
    """Return the effective raw image URL, including lazy-loading fallbacks."""
    raw = (
        image.get("data-src")
        or image.get("data-original")
        or image.get("data-lazy-src")
        or image.get("src")
    )
    if raw and raw == image.get("src"):
        if target := _verified_chsi_image_url(image):
            return target
    if not raw and image.get("srcset"):
        raw = str(image["srcset"]).split(",", 1)[0].strip().split(" ", 1)[0]
    return str(raw or "")


def _verified_chsi_image_url(image: Tag) -> str:
    """Resolve one CHSI image migrated from its matching WCM download ID."""
    src = str(image.get("src") or "").strip()
    oldsrc = str(image.get("oldsrc") or "").strip()
    saved = str(image.get("_fcksavedurl") or "").strip()
    source_match = _WCM_CHSI_IMAGE_SRC.fullmatch(src)
    saved_match = _WCM_CHSI_IMAGE_SAVED.fullmatch(saved)
    if not source_match or oldsrc != src or not saved_match:
        return ""
    image_id = source_match.group(1)
    if saved_match.group(1) != image_id:
        return ""
    return f"https://yz.chsi.com.cn/news/file.do?method=downFile&id={image_id}"


def _ueditor_prefix_text(node: Tag | NavigableString) -> str | None:
    if isinstance(node, NavigableString):
        return None if isinstance(node, Comment) else str(node)
    if node.name != "span" or set(node.attrs) - {"style"} or is_hidden(node):
        return None
    parts = [_ueditor_prefix_text(child) for child in node.children]
    return "".join(parts) if all(part is not None for part in parts) else None


def is_legacy_ueditor_attachment_icon(image: Tag, base_url: str) -> bool:
    """Match an empty UEditor file icon directly before its named document link.

    Only remove icons whose numeric source host and non-default port make the
    image unavailable to the public image archive. The link remains visible.
    """
    raw_source = str(image.get("src") or "")
    if (
        image.name != "img"
        or "filetypeimages/icon_" not in raw_source.casefold()
        or any(
            str(image.get(name) or "").strip()
            for name in ("alt", "title", "aria-label", "data-title", "data-caption", "longdesc")
        )
        or any(
            image.has_attr(name)
            for name in ("data-src", "data-original", "data-lazy-src", "srcset")
        )
        or image.find_parent("a") is not None
    ):
        return False

    source = normalize_url(raw_source, base_url)
    if not source:
        return False
    try:
        parts = urlsplit(source)
        hostname = parts.hostname
        port = parts.port
        if (
            parts.scheme not in {"http", "https"}
            or parts.username is not None
            or parts.password is not None
            or parts.query
            or parts.fragment
            or not hostname
            or port is None
            or port == (443 if parts.scheme == "https" else 80)
        ):
            return False
        ipaddress.ip_address(hostname)
    except ValueError:
        return False

    icon = _UEDITOR_ATTACHMENT_ICON.search(parts.path)
    if icon is None:
        return False
    # Allow only a generic attachment marker before the icon. Other text may be
    # a caption, so retain the image when it appears in that context.
    prefix_parts = []
    for sibling in image.previous_siblings:
        prefix_part = _ueditor_prefix_text(sibling)
        if prefix_part is None:
            return False
        prefix_parts.append(prefix_part)
    prefix = "".join(reversed(prefix_parts)).strip()
    if prefix and prefix not in _UEDITOR_ATTACHMENT_PREFIXES:
        return False

    # The anchor must be the only content after the icon, avoiding prose after it.
    anchor = image.next_sibling
    while (
        isinstance(anchor, NavigableString)
        and not isinstance(anchor, Comment)
        and not str(anchor).strip()
    ):
        anchor = anchor.next_sibling
    if not isinstance(anchor, Tag) or anchor.name != "a" or not anchor.has_attr("href"):
        return False
    for sibling in anchor.next_siblings:
        if (
            not isinstance(sibling, NavigableString)
            or isinstance(sibling, Comment)
            or str(sibling).strip()
        ):
            return False
    if anchor.get("download") is not None or anchor.get("role", "").casefold() == "button":
        return False
    if any(
        any(marker in str(name).casefold() for marker in ("btn", "button", "download", "attach"))
        for name in anchor.get("class", [])
    ):
        return False
    label = " ".join(anchor.get_text(" ", strip=True).split())
    if not label or anchor.find(["a", "button", "img", "script", "style"]):
        return False
    figure = image.find_parent("figure")
    if (
        figure is not None
        and (caption := figure.find("figcaption"))
        and caption.get_text(strip=True)
    ):
        return False

    target = normalize_url(str(anchor["href"]), base_url)
    if not target or not document_asset_url(target):
        return False
    target_parts = urlsplit(target)
    suffix = splitext(target_parts.path)[1].casefold()
    label_suffix = splitext(label)[1].casefold()
    kind = icon.group("kind").casefold()
    return suffix in _UEDITOR_ICON_SUFFIXES[kind] and label_suffix == suffix


def is_bwc_ueditor_spacer(image: Tag, base_url: str) -> bool:
    """Match the unlinked BWC UEditor upload spacer, not content images."""
    if (
        image.name != "img"
        or image.find_parent("a") is not None
        or str(image.get("title") or "").strip() != "正在上传..."
        or any(str(image.get(name) or "").strip() for name in ("alt", "aria-label", "data-caption"))
        or any(
            image.has_attr(name)
            for name in ("data-src", "data-original", "data-lazy-src", "srcset")
        )
    ):
        return False
    source = normalize_url(str(image.get("src") or ""), base_url)
    if not source:
        return False
    try:
        parts = urlsplit(source)
    except ValueError:
        return False
    return (
        parts.scheme == "https"
        and parts.netloc == "bwc.ustc.edu.cn"
        and not parts.query
        and not parts.fragment
        and parts.path.casefold().endswith("/ueditor/themes/default/images/spacer.gif")
    )


def is_vsb_undefined_image(image: Tag) -> bool:
    """Match VSB images whose raw attributes identify JavaScript placeholders."""

    title = image.get("title")
    if (
        image.name != "img"
        or str(image.get("alt") or "").strip() != "undefined"
        or (title is not None and str(title).strip() != "undefined")
        or image.get("vsbhref") != "vurl"
    ):
        return False

    urls = tuple(str(image.get(attr) or "").strip() for attr in ("src", "orisrc", "vurl"))
    if any(url.startswith("//") for url in urls):
        return False
    try:
        src, original, video = (urlsplit(url) for url in urls)
    except ValueError:
        return False
    src_path, original_path = src.path.lower(), original.path.lower()
    suffix = splitext(src_path)[1]
    if (
        any(url.scheme or url.netloc for url in (src, original, video))
        or not src_path.startswith(("/__local/", "/_upload/article/images/"))
        or suffix not in _VSB_RASTER_SUFFIXES
        or not original_path.startswith("/__local/")
        or splitext(original_path)[1] not in _VSB_RASTER_SUFFIXES
        or not video.path.lower().startswith("/_vsl/")
    ):
        return False
    if title is not None and src_path.startswith("/__local/"):
        return True
    if any(image.get(attr) for attr in ("data-src", "data-original", "data-lazy-src", "srcset")):
        return False
    # Without a second placeholder label, require the VSB URL to identify the same raster type.
    return title is not None or (video.query == f"e={suffix}" and not video.fragment)


def vsb_undefined_image_urls(html: str, base_url: str) -> set[str]:
    """Return URLs whose occurrences in the source all carry VSB placeholders."""

    if "undefined" not in html:
        return set()
    soup = BeautifulSoup(html, "html.parser")
    images = soup.find_all("img")
    matching = [image for image in images if is_vsb_undefined_image(image)]
    if not matching:
        return set()
    placeholders = {
        url for image in matching if (url := normalize_url(str(image.get("src") or ""), base_url))
    }
    for image in images:
        url = normalize_url(image_source_candidate(image), base_url)
        if url in placeholders and not is_vsb_undefined_image(image):
            placeholders.remove(url)
    return placeholders


class _ArticleConverter(MarkdownConverter):
    def __init__(self, *, table_paragraphs: set[int], **options):
        super().__init__(**options)
        self._footnote_cells: dict[int, bool] = {}
        self._table_paragraphs = table_paragraphs
        self._cell_paragraphs: dict[int, list[str]] = {}

    def convert_p(self, el, text, parent_tags):
        paragraph = super().convert_p(el, text, parent_tags)
        if id(el) in self._table_paragraphs:
            self._cell_paragraphs.setdefault(id(el.parent), []).append(paragraph)
        return paragraph

    def convert_td(self, el, text, parent_tags):
        paragraphs = self._cell_paragraphs.pop(id(el), [])
        # GFM can parse even single tildes as paired strikethrough, which the
        # CommonMark parser below cannot use to validate a break.
        if len(paragraphs) > 1 and "".join(paragraphs) == text and text.count("~") < 2:
            # Keep the spaces that separate Markdown delimiters. GFM needs one
            # physical line, so the reader decodes the breaks after parsing it.
            separated = "&#10;".join(paragraphs)
            inline = _MARKDOWN_PARSER.parseInline(separated.strip().replace("\n", " "))[0].children
            # The reader repairs some unparsed bold markers using exact source
            # offsets. A decoded reference in the same text invalidates that
            # comparison. Breaks inside emphasis or links are also ambiguous.
            has_bold_delimiters = "**" in text
            plain_breaks = sum(
                token.content.count("\n")
                for token in inline or ()
                if token.type == "text"
                and token.level == 0
                and not (has_bold_delimiters and "**" in token.content)
            )
            if plain_breaks == len(paragraphs) - 1:
                text = separated
        return super().convert_td(el, text, parent_tags)

    def convert_a(self, el, text, parent_tags):
        if (
            ("[" in text or "]" in text)
            and "_noformat" not in parent_tags
            and document_asset_url(str(el.get("href") or ""))
            and el.find(["a", "code", "img", "pre"]) is None
        ):
            text = _escape_unmatched_brackets(text)
        return super().convert_a(el, text, parent_tags)

    def escape(self, text, parent_tags):
        """Escape literal punctuation that can join generated Markdown syntax.

        ``markdownify`` escapes most Markdown punctuation, but leaves ``!``
        untouched.  A source text node ending in ``!`` immediately before an
        HTML link therefore joins the link's generated ``[...](...)`` syntax
        and becomes an image.  Escape the source character while preserving
        the converter's normal handling of preformatted/code content.
        """
        text = super().escape(text, parent_tags)
        if "_noformat" not in parent_tags:
            text = text.replace("!", r"\!")
            if (
                "a" in parent_tags
                and parent_tags & {"td", "th"}
                and not parent_tags & _VERBATIM_TAGS
            ):
                # An unescaped pipe in a link label opens a new GFM cell.
                text = re.sub(r"(?<!\\)((?:\\\\)*)\|", r"\1\\|", text)
        return text

    def convert_sup(self, el, text, parent_tags):
        if (
            "table" in parent_tags
            and parent_tags & {"td", "th"}
            and not parent_tags & _TABLE_FOOTNOTE_PROTECTED
            and all(child.name in {"span", "font"} for child in el.find_all(True))
        ):
            mark = el.get_text()
            cell = el.find_parent(["td", "th"])
            if (
                cell is not None
                and mark in _TABLE_FOOTNOTE_MARKS
                and text == mark.replace("*", r"\*")
                and (not parent_tags & _BOLD_TAGS or _safe_bold_footnote(el))
            ):
                cell_key = id(cell)
                if cell_key not in self._footnote_cells:
                    # The reader matches caret pairs within each Markdown text node.
                    # Keep authored delimiters, bare URLs and verbatim or math cells intact.
                    content = cell.get_text()
                    self._footnote_cells[cell_key] = not (
                        _TABLE_FOOTNOTE_DELIMITERS.search(
                            _ISOLATED_NUMERIC_CITATION.sub(" ", content)
                        )
                        or _BARE_LINK.search(content)
                        or cell.find(["math", "mjx-container", *_VERBATIM_TAGS])
                        or cell.select_one("[data-latex], .katex, .MathJax")
                    )
                if self._footnote_cells[cell_key]:
                    return f"^{text}^"
        return super().convert_sup(el, text, parent_tags)

    def convert_img(self, el, text, parent_tags):
        # Base64-inlined images are unusable in Markdown and can be megabytes.
        src = el.get("src") or ""
        if src.startswith("data:"):
            return ""
        # markdownify inserts alt attributes directly into a Markdown label.
        # Escape their literal text so brackets/backslashes cannot introduce
        # nested images or close the label around the registered source URL.
        alt = _IMAGE_ALT_CONVERTER.escape(el.get("alt") or "", parent_tags)
        # markdownify normally substitutes alt text for every image inside
        # a cell, even through nested paragraphs and links. Only opt in for
        # local images. Keep headings and code outside this case unchanged.
        if (
            parent_tags & {"td", "th"}
            and "_noformat" not in parent_tags
            and _LOCAL_IMAGE.fullmatch(src)
            and src[len(IMAGE_PROXY_PREFIX) :] in self.options["image_sources"]
        ):
            parent_tags = parent_tags - {"_inline"}
            # A literal label such as 文本框:l would start a Markdown directive.
            alt = re.sub(r":(?=[a-zA-Z])", r"\\:", re.sub(r"[\r\n]+", " ", alt))
            # The base converter escapes quotes in titles, but an unescaped
            # pipe would terminate the cell.
            if el.get("title"):
                title = re.sub(r"[\r\n]+", " ", el["title"])
                el["title"] = title.replace("\\", "\\\\").replace("|", r"\|")
        el["alt"] = alt
        return super().convert_img(el, text, parent_tags)


def _escape_unmatched_brackets(text: str) -> str:
    """Keep an unmatched source bracket from truncating the Markdown link label."""
    opening: list[int] = []
    unmatched: list[int] = []
    preceding_slashes = 0
    for index, char in enumerate(text):
        if char in "[]" and preceding_slashes % 2 == 0:
            if char == "[":
                opening.append(index)
            elif opening:
                opening.pop()
            else:
                unmatched.append(index)
        preceding_slashes = preceding_slashes + 1 if char == "\\" else 0
    # A closing bracket is unmatched only when there are no pending openings.
    # Any unmatched openings therefore follow all unmatched closings.
    unmatched.extend(opening)
    if not unmatched:
        return text
    parts: list[str] = []
    start = 0
    for index in unmatched:
        parts.extend((text[start:index], "\\"))
        start = index
    parts.append(text[start:])
    return "".join(parts)


def _restore_escaped_tags(html: str) -> str:
    """Unescape FCKeditor-style escaped tags when they dominate the markup."""
    if len(_ESCAPED_TAG_TRIGGER.findall(html)) < _ESCAPED_TAG_THRESHOLD:
        return html
    return _ESCAPED_TAG.sub(lambda match: html_module.unescape(f"&lt;{match.group(1)}&gt;"), html)


def _split_wcm_image_attribute_tail(value: str) -> tuple[dict[str, str], str] | None:
    """Parse the attribute prefix and return its untouched caption suffix."""
    quote = ""
    tag_end = -1
    for index, char in enumerate(value):
        if quote:
            if char == quote:
                quote = ""
        elif char in "\"'":
            quote = char
        elif char == ">":
            tag_end = index
            break
    if tag_end < 0:
        return None

    prefix, caption = value[: tag_end + 1], value[tag_end + 1 :]
    probe = BeautifulSoup(f"<img {prefix.replace(chr(160), ' ')}", "html.parser")
    image = probe.find("img")
    if image is None or any(
        isinstance(child, Tag) and child is not image for child in probe.contents
    ):
        return None
    return (
        {str(name).lower(): str(value).strip() for name, value in image.attrs.items()},
        caption,
    )


def _wcm_tail_matches_image(
    attributes: Mapping[str, str], image: Tag, *, linked_images: list[Tag]
) -> bool:
    """Require an exact source match or a verified WCM basename alias."""
    image_src = str(image.get("src") or "").strip()
    if image_src and image_src in {attributes.get(name, "") for name in _WCM_IMAGE_RESIDUE_MARKERS}:
        return True

    basenames = {
        str(candidate.get("src") or "").rsplit("/", 1)[-1].lower()
        for candidate in linked_images
        if candidate.get("src")
    }
    fcksavedurl = attributes.get("_fcksavedurl", "")
    oldsrc = attributes.get("oldsrc", "")
    return bool(
        _WCM_WEBPIC_IMAGE_PATH.search(fcksavedurl)
        and fcksavedurl.rsplit("/", 1)[-1].lower() in basenames
        or _WCM_UPLOAD_IMAGE_PATH.search(oldsrc)
        and oldsrc.rsplit("/", 1)[-1].lower() in basenames
    )


def _wcm_linked_caption(caption: str, oldsrc: str, image: Tag, anchor: Tag) -> str:
    """Some linked images have a second, separately closed webpic field."""
    if not caption.lstrip().lower().startswith("_fcksavedurl"):
        return caption
    parsed = _split_wcm_image_attribute_tail(caption)
    if parsed is None:
        return caption
    attributes, rest = parsed
    target = attributes.get("_fcksavedurl", "")
    if set(attributes) != {"_fcksavedurl"} or not _WCM_WEBPIC_IMAGE_PATH.search(target):
        return caption

    paths = (oldsrc, target, str(image.get("src") or ""), str(anchor.get("href") or ""))
    if len({path.rsplit("/", 1)[-1].casefold() for path in paths}) == 1:
        return rest
    return caption


def _repair_wcm_migrated_photo_link(
    anchor: Tag, image: Tag, tail: NavigableString, attributes: Mapping[str, str]
) -> None:
    """Point a stale bare filename at the same migrated image shown in the link."""
    if (
        set(anchor.attrs) != {"href", "target", "oldsrc", "_fcksavedurl"}
        or anchor["target"] != "_blank"
        or image.attrs.keys() - {"src", "alt", "border"}
    ):
        return
    src = str(image.get("src") or "")
    upload = _WCM_MIGRATED_PHOTO.fullmatch(src)
    saved = attributes.get("_fcksavedurl", "")
    if (
        upload is None
        or anchor["href"] != upload[1]
        or anchor["oldsrc"] != src
        or attributes.get("oldsrc") != src
        or anchor["_fcksavedurl"] != saved
        or not _WCM_YOUTH_PHOTO.fullmatch(saved)
        or anchor.find_parent("a") is not None
    ):
        return

    # The only remaining content may be a layout break after the editor tail.
    children = [
        child
        for child in anchor.contents
        if type(child) is not NavigableString or str(child).strip()
    ]
    if len(children) not in (2, 3) or children[0] is not image or children[1] is not tail:
        return
    if len(children) == 3:
        last = children[2]
        if not isinstance(last, Tag) or last.name != "br" or last.attrs:
            return
    anchor["href"] = src


def _strip_wcm_image_attribute_residue(soup: BeautifulSoup) -> None:
    """Drop WCM/FCKeditor attribute tails beside a verified article image."""
    for node in list(soup.find_all(string=True)):
        if isinstance(node, Comment) or not _WCM_IMAGE_RESIDUE_RE.search(str(node)):
            continue
        if node.find_parent(["pre", "code", "script", "style", "textarea", "template"]):
            continue

        previous = node.previous_sibling
        while isinstance(previous, NavigableString) and not str(previous).strip():
            previous = previous.previous_sibling
        previous_image = previous if isinstance(previous, Tag) and previous.name == "img" else None
        anchor = node.find_parent("a")
        linked_images = anchor.find_all("img") if anchor else []
        image = previous_image or (linked_images[0] if linked_images else None)
        if image is None:
            continue

        parsed = _split_wcm_image_attribute_tail(str(node))
        if parsed is None:
            continue
        attributes, caption = parsed
        names = set(attributes)
        if (
            names & _WCM_IMAGE_RESIDUE_MARKERS
            and names <= _WCM_IMAGE_RESIDUE_ATTRS
            and _wcm_tail_matches_image(
                attributes,
                image,
                linked_images=linked_images if anchor else [],
            )
        ):
            if anchor and "oldsrc" in attributes:
                if not caption.strip():
                    _repair_wcm_migrated_photo_link(anchor, image, node, attributes)
                caption = _wcm_linked_caption(caption, attributes["oldsrc"], image, anchor)
            if caption:
                node.replace_with(caption)
            else:
                node.extract()


def _broken_wcm_document_open(
    text: str,
) -> tuple[str, dict[str, str], str] | None:
    """Parse a narrow, unclosed WCM attachment anchor found as visible text."""
    start = _WCM_BROKEN_ANCHOR_START.search(text)
    if start is None:
        return None

    attributes: dict[str, str] = {}
    position = start.end()
    while match := _WCM_BROKEN_ANCHOR_ATTR.match(text, position):
        name = match.group("name").lower()
        if name in attributes:
            return None
        attributes[name] = match.group("value")
        position = match.end()

    if (
        not {"href", "oldsrc"} <= attributes.keys()
        or text[position:].lstrip().startswith(">")
        or re.match(r"\s+[a-z_:][\w:.-]*\s*=", text[position:], re.I)
    ):
        return None
    return text[: start.start()], attributes, text[position:]


def _matching_wcm_document_href(attributes: Mapping[str, str], base_url: str) -> str:
    href = normalize_url(attributes["href"], base_url)
    if not href:
        return ""
    try:
        original = urlsplit(attributes["href"])
        saved = urlsplit(attributes["oldsrc"])
        if original.username is not None or saved.username is not None:
            return ""
        if not same_origin(href, base_url) or (
            (saved.netloc or saved.scheme)
            and not same_origin(normalize_url(attributes["oldsrc"], base_url), base_url)
        ):
            return ""
    except ValueError:
        return ""
    name = unquote(urlsplit(href).path).rsplit("/", 1)[-1].casefold()
    if not name.endswith((".doc", ".docx", ".pdf")):
        return ""
    return href if name == unquote(saved.path).rsplit("/", 1)[-1].casefold() else ""


def _next_nonblank_sibling(node: NavigableString) -> Tag | None:
    sibling = node.next_sibling
    while isinstance(sibling, NavigableString) and not str(sibling).strip():
        sibling = sibling.next_sibling
    return sibling if isinstance(sibling, Tag) else None


def _wcm_pdf_caption(prefix: str) -> tuple[str, str, str]:
    """Return the prose before the caption, the caption and the remaining prose."""
    titles = list(_WCM_PDF_TITLE.finditer(prefix))
    if len(titles) == 1:
        title = titles[0]
        return prefix[: title.start()], title.group(), prefix[title.end() :]

    short_title = prefix.strip()
    if (
        short_title
        and len(short_title) <= 18
        and re.search(r"[^\W_]", short_title)
        and not re.search(r"https?://|[<>，,。.!！?？；;：:（）()]", short_title, re.I)
    ):
        before = prefix[: len(prefix) - len(prefix.lstrip())]
        after = prefix[len(prefix.rstrip()) :]
        return before, short_title, after
    return prefix, "附件（PDF）", ""


def _strip_broken_wcm_document_fields(soup: BeautifulSoup, base_url: str) -> None:
    """Recover only filename-matched, unclosed WCM document anchors."""
    for node in list(soup.find_all(string=_WCM_IMAGE_RESIDUE_RE)):
        if isinstance(node, Comment) or node.find_parent(
            [*_VERBATIM_TAGS, "a", "script", "style", "template", "noscript"]
        ):
            continue
        if len(_WCM_IMAGE_RESIDUE_RE.findall(str(node))) != 1:
            continue
        parsed = _broken_wcm_document_open(str(node))
        if parsed is None:
            continue
        prefix, attributes, suffix = parsed
        if attributes.get("target", "") not in {"", "_blank"}:
            continue
        href = _matching_wcm_document_href(attributes, base_url)
        if not href:
            continue

        link = soup.new_tag("a", href=href)
        if urlsplit(href).path.lower().endswith(".pdf"):
            # The other URL was visible in the original notice. Do not fold
            # it into the reconstructed link, even when it names a PDF too.
            second = re.match(r"""\s*(https?://[^\s<>"']+)""", suffix, re.I)
            if attributes.get("target") or not second:
                continue
            other = normalize_url(second[1].rstrip(".,;:!?，。"), base_url)
            if not other or other == href:
                continue
            prefix, caption, rest = _wcm_pdf_caption(prefix)
            link.string = caption
            suffix = rest + suffix
        else:
            title = _next_nonblank_sibling(node)
            if (
                not attributes.get("target")
                or prefix.strip()
                or suffix.strip()
                or title is None
                or title.name != "strong"
                or not title.get_text(strip=True)
                or title.find(["a", *_VERBATIM_TAGS])
            ):
                continue
            link.append(title.extract())

        replacement: list[NavigableString | Tag] = []
        if prefix:
            replacement.append(NavigableString(prefix))
        replacement.append(link)
        if suffix:
            replacement.append(NavigableString(suffix))
        node.replace_with(*replacement)


def _restore_wcm_download_icons(soup: BeautifulSoup, base_url: str) -> None:
    """Recover an unclosed WCM attachment anchor parsed as part of its GIF."""
    origin = normalize_url(base_url)
    if not origin:
        return
    for image in soup.find_all("img", href=True, needdownload="true"):
        attributes = image.attrs
        title_fields = attributes.keys() - _WCM_DOWNLOAD_ICON_FIELDS
        if (
            attributes.get("<a") != ""
            or attributes.get("a") != ""
            or attributes.get("border") != "0"
            or attributes.get("target") != "_blank"
            or attributes.get("oldsrc") != attributes["href"]
            or not attributes.get("src")
            or len(title_fields) != 1
            or image.find_parent([*_VERBATIM_TAGS, "a", "script", "style", "template", "noscript"])
            or any(is_hidden(node) for node in (image, *image.parents))
        ):
            continue

        title_field = next(iter(title_fields))
        title = _WCM_DOWNLOAD_ICON_TITLE.fullmatch(title_field)
        if not title or attributes[title_field] != "":
            continue

        raw_href = str(attributes["href"])
        raw_icon = str(attributes["src"])
        if any(re.search(r"[\s\x00-\x1f\x7f\\<>\"'?#@]", url) for url in (raw_href, raw_icon)):
            continue
        try:
            document, icon = urlsplit(raw_href), urlsplit(raw_icon)
        except ValueError:
            continue
        document_path = _WCM_DOWNLOAD_ICON_PATH.fullmatch(document.path)
        icon_path = _WCM_DOWNLOAD_ICON_PATH.fullmatch(icon.path)
        href, icon_url = normalize_url(raw_href, base_url), normalize_url(raw_icon, base_url)
        suffix = title[2].lower()
        if (
            not document_path
            or not icon_path
            or document_path["kind"].lower() != "files"
            or icon_path["kind"].lower() != "images"
            or document_path["directory"] != icon_path["directory"]
            or document_path["suffix"].lower() != suffix
            or icon_path["suffix"].lower() != "gif"
            or not same_origin(href, origin)
            or not same_origin(icon_url, origin)
        ):
            continue

        link = soup.new_tag("a", href=href)
        if re.fullmatch(r"(?:w0)?[0-9][0-9_-]*", title[1], re.I):
            # A generic file label lets the reader use the article title.
            link.string = f"附件.{suffix}"
        elif any(char.isalpha() for char in title[1]):
            stem = title[1]
            # The editor replaced punctuation with underscores in upload names.
            # Only recover punctuation attested by the entire opening title.
            if "_" in stem and (first := soup.find("p")) is not None:
                if (
                    first.find(True) is None
                    and not any(is_hidden(node) for node in (first, *first.parents))
                    and re.sub("[·“”]", "_", heading := first.get_text(strip=True)) == stem
                ):
                    stem = heading
            link.string = f"{stem}.{suffix}"
        else:
            continue
        image.insert_after(" ", link)


def _clean_nested_wcm_citation_titles(soup: BeautifulSoup) -> None:
    """Flatten a verified escaped citation inside a link title."""
    for outer in soup.find_all("a", title=True):
        if outer.find_parent([*_VERBATIM_TAGS, "script", "style", "template", "noscript"]):
            continue
        title = str(outer.get("title", ""))
        saved_urls = [value for _, value in _WCM_NESTED_CITATION_ATTR.findall(title)]
        if len(saved_urls) != 3:
            continue
        citation = BeautifulSoup(title, "html.parser")
        links = citation.find_all("a", href=True)
        if len(links) != 1 or citation.find([*_VERBATIM_TAGS, "script", "style"]):
            continue
        source = links[0]
        href = str(source["href"])
        try:
            outer_path = urlsplit(str(outer.get("href") or "")).path.lower()
            parsed_href = urlsplit(href)
        except ValueError:
            continue
        if not outer_path.endswith((".jpg", ".jpeg", ".png", ".gif", ".webp")):
            continue
        if (
            parsed_href.scheme.lower() not in {"http", "https"}
            or not parsed_href.hostname
            or parsed_href.username is not None
            or any(saved_url != href for saved_url in saved_urls)
            or citation.find("img")
        ):
            continue
        plain_text = citation.get_text(" ", strip=True)
        if not plain_text:
            continue
        outer["title"] = f"{plain_text} ({href})"


# A single escaped tag is normally a literal example. Legacy WCM exports
# sometimes omit the closing ">" and repeat the upload path in OLDsrc. Stop
# there so a caption pasted right after the quote remains ordinary text.
_WCM_FRAGMENT = re.compile(
    r"""<img(?=\s)(?![^<>]*>)[^<>]{1,2048}?\soldsrc\s*=\s*"""
    r"""(?:"[^"<>]{1,512}"|'[^'<>]{1,512}'|[^\s'"<>]{1,512}(?![^\s<>]))"""
    r"""(?:\s+_fcksavedurl=https?://[^\s<>]+\s+p=\s*$)?""",
    re.IGNORECASE,
)
_WCM_UPLOAD = re.compile(
    r"/_upload/article/images/(?:[\w-]+/)+[\w.-]+\.(?:jpe?g|png|gif|bmp)", re.IGNORECASE
)


def _restore_wcm_images(soup: BeautifulSoup) -> None:
    for node in soup.find_all(string=_WCM_FRAGMENT):
        if type(node) is not NavigableString or node.find_parent(
            ["code", "pre", "script", "style", "textarea", "samp", "kbd"]
        ):
            continue
        text = str(node)
        start = 0
        for match in _WCM_FRAGMENT.finditer(text):
            fragment = BeautifulSoup(match[0] + ">", "html.parser")
            image = fragment.find("img")
            if not image:
                continue
            source = str(image.get("src") or "")
            path = str(image.get("oldsrc") or "")
            if not _WCM_UPLOAD.fullmatch(path):
                continue
            # Some migrated articles include a different campus host on src.
            # Use it only with the same upload path and a normal campus URL.
            if source != path and not re.fullmatch(
                r"(?i:https?://(?:[a-z0-9-]+\.)+ustc\.edu\.cn)" + re.escape(path), source
            ):
                continue
            # Rebuild just the image, never arbitrary attributes or siblings.
            if match.start() > start:
                node.insert_before(NavigableString(text[start : match.start()]))
            attrs = {k: image[k] for k in ("src", "alt", "title") if k in image.attrs}
            node.insert_before(soup.new_tag("img", attrs=attrs))
            start = match.end()
        if start:
            if text[start:]:
                node.insert_before(NavigableString(text[start:]))
            node.extract()


def _media_label(node, fallback: str) -> str:
    match = _SUDYFILE_TITLE.search(str(node.get("sudyfile-attr") or ""))
    title = match.group(1).strip() if match else ""
    return f"{fallback}: {title}" if title else fallback


def _replace_players(soup: BeautifulSoup, base_url: str) -> None:
    """Swap JS-only player containers for a link to the underlying media file."""
    for attribute, label in _PLAYER_URL_ATTRS:
        for node in soup.select(f"[{attribute}]"):
            # VSB puts ``vurl`` on ordinary images as well as on its video
            # player containers.  An image's attribute is metadata for the
            # image and must not turn the image into a video link.
            if node.name == "img":
                continue
            raw = str(node.get(attribute) or "").strip()
            if not raw:
                continue
            target = normalize_url(raw, base_url) if base_url else ""
            target = target or raw
            anchor = soup.new_tag("a", href=target)
            anchor.string = _media_label(node, label)
            node.replace_with(anchor)


def _replace_videos(soup: BeautifulSoup, base_url: str) -> None:
    """Render native videos as links without leaking poster images.

    ``markdownify`` treats a ``video[poster]`` as an image wrapped in a link.
    Poster URLs are not article image sources, so retaining that output would
    produce a Markdown image with no registered local proxy.  Keep the video
    itself useful by linking to its first HTTP(S) source and discard the
    poster/fallback markup.
    """
    for node in soup.find_all("video"):
        raw = str(node.get("src") or "").strip()
        if not raw:
            source = node.find("source", src=True)
            raw = str(source.get("src") or "").strip() if source else ""
        if not raw:
            node.decompose()
            continue
        target = normalize_url(raw, base_url) if base_url else ""
        target = target or raw
        anchor = soup.new_tag("a", href=target)
        anchor.string = _media_label(node, "视频")
        node.replace_with(anchor)


def embedded_media(root: Tag, base_url: str) -> Iterator[tuple[Tag, str]]:
    """Find the direct MP3/MP4 behind a visible plug-in, ignoring its settings."""
    protected = _VERBATIM_TAGS | {
        "a",
        "aside",
        "audio",
        "footer",
        "header",
        "iframe",
        "nav",
        "noscript",
        "object",
        "source",
        "template",
        "video",
    }
    for node in root.find_all("embed", src=True):
        if node.has_attr("style") or node.find_parent(protected):
            continue
        if any(is_hidden(parent) for parent in (node, *node.parents)):
            continue

        raw = str(node["src"]).strip()
        target = normalize_url(raw, base_url)
        if not target or raw.startswith(("#", "?")) or re.search(r"[\\<>\x00-\x1f]", raw):
            continue
        # Use the same URL as document discovery. Do not turn credentials,
        # local network addresses, or player pages into download links.
        parts = urlsplit(target)
        host = parts.hostname or ""
        if (
            "@" in urlsplit(raw).netloc
            or not re.fullmatch(r"(?:[\w-]+\.)+[a-z]{2,}", host, re.ASCII)
            or host.endswith((".localhost", ".local", ".internal", ".lan"))
        ):
            continue
        if parts.path.lower().endswith((".mp3", ".mp4")):
            yield node, target


def _replace_embedded_media(soup: BeautifulSoup, base_url: str) -> None:
    # Keep playback fragments in the reader, separate from document lookup keys.
    for node, target in embedded_media(soup, base_url):
        href = target.replace(" ", "%20").replace("(", "%28").replace(")", "%29")
        if fragment := urlsplit(str(node["src"]).strip()).fragment:
            href += "#" + quote(fragment, safe="=,:&%")
        anchor = soup.new_tag("a", href=href)
        anchor.string = "音频" if urlsplit(target).path.lower().endswith(".mp3") else "视频"
        node.replace_with(anchor)


def _inline_pdf_viewers(soup: BeautifulSoup, base_url: str) -> None:
    """Keep VSB's scan images or link a PDF-only viewer at its original position."""
    for script in soup.find_all("script"):
        value = script.string or script.get_text()
        if "vsb_pdf_image_data" not in value:
            continue
        urls = _VSB_PDF_IMAGE.findall(value)
        if not urls:
            match = _VSB_PDF_ONLY.fullmatch(value)
            if (
                not match
                or script.find_parent("a")
                or not (
                    script.find_parent(class_="v_news_content")
                    or script.find_parent(id="vsb_content")
                )
            ):
                continue
            target = normalize_url(match["url"], base_url)
            if not target or not same_origin(target, normalize_url(base_url)):
                continue
            if not urlsplit(target).path.lower().endswith(".pdf"):
                continue
            link = soup.new_tag("a", href=target)
            link.string = "附件"
            script.replace_with(link)
            continue
        container = soup.new_tag("p")
        for raw in urls:
            src = normalize_url(raw, base_url) if base_url else ""
            image = soup.new_tag("img", src=src or raw)
            container.append(image)
            container.append("\n")
        script.replace_with(container)


def _drop_empty_headings(soup: BeautifulSoup) -> None:
    """Remove empty headings; unwrap image-only ones so the image survives."""
    for node in soup.find_all(_HEADING_TAGS):
        if node.get_text(strip=True):
            continue
        images = node.find_all("img")
        if images:
            node.replace_with(*list(node.children))
        else:
            node.decompose()


def _unwrap_headings_with_paragraph_images(soup: BeautifulSoup) -> None:
    """Restore images from malformed headings that directly wrap paragraphs.

    Markdownify treats descendants of a heading as inline content, so its
    image converter replaces paragraph images with alt text. Split the
    malformed wrapper around its direct paragraphs, retaining any real inline
    heading content as heading nodes in its original position.
    """

    for heading in soup.find_all(_HEADING_TAGS):
        children = list(heading.children)
        paragraphs = [child for child in children if isinstance(child, Tag) and child.name == "p"]
        if len(paragraphs) > 1 and any(paragraph.find("img") for paragraph in paragraphs):
            replacement: list[Tag | NavigableString] = []
            inline_run: list[Tag | NavigableString] = []

            def flush_inline_run() -> None:
                if not inline_run:
                    return
                has_content = any(
                    not isinstance(child, Comment)
                    and (
                        child.get_text(strip=True) if isinstance(child, Tag) else str(child).strip()
                    )
                    for child in inline_run
                )
                if has_content:
                    inline_heading = soup.new_tag(heading.name, attrs=heading.attrs)
                    inline_heading.extend(inline_run)
                    replacement.append(inline_heading)
                else:
                    replacement.extend(inline_run)
                inline_run.clear()

            for child in children:
                if isinstance(child, Tag) and child.name == "p":
                    flush_inline_run()
                    replacement.append(child)
                else:
                    inline_run.append(child)
            flush_inline_run()
            heading.replace_with(*replacement)


def _absolutize_images(
    soup: BeautifulSoup,
    base_url: str,
    image_sources: Mapping[str, str] | None = None,
    *,
    strict_image_sources: bool = False,
) -> None:
    """Rewrite relative/lazy image URLs against the page URL in place.

    Site-relative ``src`` values (e.g. ``/__local/...``) break as soon as the
    Markdown leaves the dashboard, and lazy-loaded images only carry
    ``data-src``.  Normalize both, plus ``srcset`` candidates, when the page
    URL is known.
    """
    for image in soup.find_all("img"):
        raw = image_source_candidate(image)
        srcset = str(image.get("srcset") or "")
        srcset_candidates: list[str] = []
        if srcset:
            for part in srcset.split(","):
                bits = part.split()
                if not bits:
                    continue
                absolute = normalize_url(bits[0], base_url)
                candidate = absolute or bits[0]
                if image_sources is not None and absolute:
                    registered = image_sources.get(image_source_hash(absolute))
                    if registered == absolute:
                        candidate = local_image_url(absolute)
                srcset_candidates.append(" ".join([candidate, *bits[1:]]))
            if srcset_candidates:
                image["srcset"] = ", ".join(srcset_candidates)
                if not raw:
                    raw = srcset.split(",", 1)[0].strip().split(" ", 1)[0]
        if raw:
            absolute = normalize_url(str(raw), base_url)
            if absolute:
                destination = absolute
                if image_sources is not None:
                    registered = image_sources.get(image_source_hash(absolute))
                    if registered != absolute:
                        if strict_image_sources:
                            image.decompose()
                            continue
                    else:
                        destination = local_image_url(absolute)
                image["src"] = destination
            elif strict_image_sources and image_sources is not None:
                image.decompose()
        elif strict_image_sources and image_sources is not None:
            image.decompose()


def _repair_nested_list_items(soup: BeautifulSoup) -> None:
    """Restore sibling items saved as a chain of direct li children."""
    for item in soup.find_all("li"):
        parent = item.parent
        if parent is None or parent.name != "li" or parent.attrs or item.attrs:
            continue
        group = parent.parent
        if (
            group is None
            or group.name not in {"ol", "ul"}
            or group.attrs
            or parent.find_parent(["a", "table", *_VERBATIM_TAGS])
            or parent.find("li", recursive=False) is not item
            or any(
                isinstance(sibling, Tag) or (not isinstance(sibling, Comment) and sibling.strip())
                for sibling in item.next_siblings
            )
        ):
            continue
        # With a single trailing item, moving it keeps article content in order.
        parent.insert_after(item)


_WEBPLUS_NEWS_EDITORS = (["Custom_UnionStyle"], ["cas_content"])


def _webplus_news_line(block: Tag) -> str | None:
    """Read text and layout breaks without interpreting code or styled fragments."""
    if block.attrs or not _attachment_node_visible(block):
        return None
    parts = []
    for child in block.descendants:
        if type(child) is NavigableString:
            if "\n" in child or "\r" in child or "\t" in child:
                return None
            parts.append(str(child))
        elif isinstance(child, Tag) and child.name == "br" and not child.attrs:
            parts.append("\n")
        elif (
            isinstance(child, Tag)
            and child.name == "font"
            and set(child.attrs) == {"style"}
            and re.fullmatch(r"font-size:\s*\d+(?:\.\d+)?pt;?", str(child["style"]), re.I)
        ):
            continue
        else:
            return None
    text = "".join(parts).strip(" \u3000\xa0")
    # Repeated trailing breaks are editor paragraph padding. A leading
    # break or an isolated final break may instead be intentional layout.
    if text.startswith("\n") or (text.endswith("\n") and not text.endswith("\n\n")):
        return None
    text = text.rstrip("\n")
    if not text or re.fullmatch(r"\d{4}-\d{1,2}-\d{1,2}", text):
        return text
    # Each explicit break can introduce a new Markdown block. A single
    # ambiguous row must keep the original preformatted layout intact.
    for line in text.split("\n"):
        if (
            not re.match(r"(?:[一-龥]|[（(]图|\d+[年月日])", line)
            or line.count(" ") > 1
            or re.search(r"[^\S ]|[{}|=<>#_\[\]\\\x60~]|\w+\(", line)
            or re.match(r"[一二三四五六七八九十]+、", line)
        ):
            return None
    return text


def _restore_webplus_photo_prose(article: Tag) -> None:
    """Some WebPlus photo stories put each line of running text in its own pre."""
    lines = []
    for editor in article.find_all("div", recursive=False):
        if editor.get("class") not in _WEBPLUS_NEWS_EDITORS:
            continue
        for block in editor.find_all("pre", recursive=False):
            text = _webplus_news_line(block)
            if text is None:
                return
            lines.append((block, text))

    # Require multiple full-length Chinese sentences in the same photo story.
    sentences = [
        line
        for _, line in lines
        if line.endswith(("。", "！", "？")) and len(re.findall(r"[一-龥]", line)) >= 24
    ]
    if len(sentences) < 2:
        return
    for block, line in lines:
        if not line:
            block.decompose()
            continue
        block.name = "p"
        first, *rest = line.split("\n")
        block.string = first
        for fragment in rest:
            # The final Markdown cleanup strips spaces before newlines.
            # Use a backslash hard break for explicit interior br elements.
            block.append("\\")
            block.append(Tag(name="br"))
            block.append(fragment)


def _restore_webplus_photo_blocks(
    soup: BeautifulSoup, base_url: str, image_sources: Mapping[str, str]
) -> None:
    """Treat a registered standalone WebPlus JPEG as a paragraph."""
    base_url = normalize_url(base_url)
    articles: dict[int, Tag] = {}
    for block in soup.select(".wp_articlecontent pre"):
        if block.attrs or block.find_parent(["a", "table", "li", "dd", *_VERBATIM_TAGS]):
            continue
        # Examine the original children before unregistered images are pruned.
        children = [
            child for child in block.contents if type(child) is not NavigableString or child.strip()
        ]
        if len(children) != 1 or not isinstance(image := children[0], Tag) or image.name != "img":
            continue
        source = normalize_url(image_source_candidate(image), base_url)
        if (
            source
            and same_origin(source, base_url)
            and urlsplit(source).path.casefold().endswith((".jpg", ".jpeg"))
            and image_sources.get(image_source_hash(source)) == source
            and _attachment_node_visible(image)
        ):
            block.name = "p"
            editor = block.parent
            if editor.name == "div" and editor.get("class") in _WEBPLUS_NEWS_EDITORS:
                article = editor.parent
                if "wp_articlecontent" in article.get("class", []):
                    articles[id(article)] = article
    for article in articles.values():
        _restore_webplus_photo_prose(article)


def _prepare_image_tables(soup: BeautifulSoup) -> None:
    """Keep image cells out of code fences and indented code blocks."""
    for table in soup.find_all("table"):
        if not table.find("img", src=_LOCAL_IMAGE):
            continue
        for block in table.find_all("pre"):
            if (
                not block.get_text(strip=True)
                and block.find("img", src=_LOCAL_IMAGE)
                and not block.find("code")
            ):
                block.unwrap()
        # markdownify indents definition bodies and every list level. Some
        # older publications nest li directly in li without a list between.
        for wrapper in table.find_parents(["dd", "li"]):
            if wrapper.name == "dd" or wrapper.parent.name == "li":
                wrapper.name = "div"


def _strip_paragraph_layout_whitespace(soup: BeautifulSoup) -> None:
    """Remove source indentation from paragraphs before Markdown conversion.

    A number of Chinese CMS templates put a full-width or non-breaking space
    at the start of every paragraph.  The public article renderer supplies
    paragraph indentation itself, so retaining those characters creates a
    visibly doubled indent.  Restrict the cleanup to the first text run in a
    ``p`` element; list and code indentation remains semantic.
    """

    layout_chars = " \t\r\n\xa0\u3000"
    layout = re.compile(r"^[ \t\r\n\xa0\u3000]+")
    for paragraph in soup.find_all("p"):
        if paragraph.find_parent(["pre", "code", "li"]):
            continue
        for node in paragraph.descendants:
            if not isinstance(node, NavigableString):
                continue
            if node.find_parent(["pre", "code"]):
                break
            # Once an image or another block/line-break element has occurred,
            # following whitespace separates content from a caption/text run;
            # it is no longer paragraph-leading layout whitespace.
            has_rendered_content = False
            for previous in node.previous_elements:
                if previous is paragraph:
                    break
                if isinstance(previous, Tag) and previous.name in {
                    "img",
                    "br",
                    "hr",
                    "table",
                    "ul",
                    "ol",
                    "pre",
                    "code",
                }:
                    has_rendered_content = True
                    break
            if has_rendered_content:
                break
            value = str(node)
            normalized = layout.sub("", value)
            if normalized != value:
                node.replace_with(normalized)
            if value.strip(layout_chars):
                break


def _pasted_link_target(raw: str, label: str) -> str:
    """Separate exported hyperlink fields from spaces inside real document paths."""
    # Word's HYPERLINK switch can follow a descriptive label, not just a URL.
    if raw.endswith('" /h'):
        raw = raw.removesuffix('" /h')
    for marker in (" normalLink /tdkey ", " <br/>"):
        prefix, separator, _ = raw.partition(marker)
        if separator:
            return prefix if prefix == label else ""

    # A pasted press link may run into the actual DOI. Only accept a complete
    # DOI printed in the label and repeated at the end of the destination.
    if re.search(r"\shttps?:/", raw, re.IGNORECASE):
        doi = re.search(r": https:/{1,2}(doi\.org/10\.\d{4,9}/[\w./-]+)$", raw)
        return f"https://{label}" if doi and doi[1] == label else ""

    # A short video share contains an account, date and app code after the URL.
    video = re.fullmatch(r"(https://v\.douyin\.com/[\w-]+/) [^@\s]*@\S* \d\d/\d\d \S+:/", raw)
    if video:
        return video[1]
    if re.match(r"https?://(?:www\.)?(?:x|twitter)\.com/[^/?#]* ", raw):
        return ""  # Never guess a profile by joining pieces of a handle.
    return raw


def _unwrap_migrated_icons(soup: BeautifulSoup) -> None:
    """A WebPlus migration left stale /webpic/ links on editor icons."""
    for anchor in soup.find_all("a", href=re.compile("^/webpic/")):
        icon = anchor.find("img", src=re.compile(r"/icon_[a-z]+\.gif$"), recursive=False)
        if not icon or icon.get("alt") or icon.get("title"):
            continue
        # The named file can be adjacent, or nested when the editor failed
        # to close the icon link. Neither form gives the icon a caption.
        file = anchor.find("a", href=True, recursive=False) or anchor.next_sibling
        suffix = "." + str(icon["src"]).rsplit("_", 1)[1].removesuffix(".gif")
        if (
            isinstance(file, Tag)
            and file.name == "a"
            and str(file.get("href", "")).startswith("/_upload/article/files/")
            and document_asset_url(str(file["href"]))
            and urlsplit(str(file["href"])).path.lower().endswith(suffix)
            and urlsplit(str(anchor["href"])).path.lower().endswith(suffix)
            and file.get_text(strip=True)
            and all(node is icon or node is file for node in anchor.contents)
        ):
            anchor.unwrap()


def _absolutize_links(soup: BeautifulSoup, base_url: str) -> None:
    """Rewrite relative link hrefs (attachments, site pages) against base_url.

    Leave fragments and non-HTTP destinations alone, except for
    malformed mail addresses that would break the Markdown link.
    """
    for anchor in soup.find_all("a", href=True):
        raw = str(anchor["href"]).strip()
        if raw.lower().startswith("mailto:"):
            # Pasted contact lines sometimes include the next sentence in
            # the address. Unbalanced parentheses leak the destination into
            # the page. Keep the visible text without guessing a recipient.
            address = raw.partition("?")[0]
            if address.count("(") != address.count(")") and not anchor.find_parent(["pre", "code"]):
                anchor.unwrap()
            continue
        if not raw or raw.startswith("#"):
            continue
        absolute = normalize_url(raw, base_url)
        if not absolute:
            continue
        if " " in urlsplit(absolute).netloc:
            anchor["href"] = absolute
            continue
        if " " in raw and raw.startswith(("https://", "http://")):
            absolute = normalize_url(
                _pasted_link_target(raw, anchor.get_text(strip=True)), base_url
            )
            if not absolute:
                anchor.unwrap()
                continue
        # A space ends a Markdown link destination. Escape it here, leaving
        # existing escapes and the crawler's document lookup key intact.
        anchor["href"] = absolute.replace(" ", "%20")


def _has_link_caption(node: Tag | NavigableString) -> bool:
    if node.get_text(strip=True):
        return True
    return (
        isinstance(node, Tag) and node.name == "img" and bool(node.get("alt") or node.get("title"))
    )


def _empty_download_title(anchor: Tag, origin: str) -> bool:
    before = anchor.previous_sibling
    start = anchor.contents[0] if anchor.contents else None
    href = str(anchor["href"])
    return (
        isinstance(before, NavigableString)
        and before.endswith("《")
        and isinstance(start, NavigableString)
        and start.startswith("》")
        and same_origin(href, origin)
        and document_asset_url(href)
    )


def _leading_caption(outer: Tag, inner: Tag) -> tuple[list[Tag | NavigableString], bool]:
    """Find the first link's label and whether its neighbour needs a space."""
    # An editor can open the next link before closing the preceding one.
    # Move only the leading caption, leaving the next file's icon in place.
    first = inner
    while first.parent is not outer and not any(
        _has_link_caption(node) for node in first.previous_siblings
    ):
        first = first.parent
    prefix = list(first.previous_siblings)[::-1]
    while prefix and not _has_link_caption(prefix[-1]):
        prefix.pop()
    # A formatted title may be followed by ordinary prose and the
    # opening 《 of the next document, still inside the first link.
    separate = True
    if (
        len(prefix) > 1
        and isinstance(prefix[-1], NavigableString)
        and prefix[-1].endswith("《")
        and isinstance(prefix[-2], Tag)
        and document_asset_url(str(inner["href"]))
    ):
        tail = inner.find_all(string=True)
        if len(tail) > 1 and tail[-1].startswith("》"):
            inner.insert_after(tail[-1].extract())
            prefix.pop()
            separate = False
    return prefix, separate


def _separate_nested_links(soup: BeautifulSoup, base_url: str) -> None:
    """Split malformed editor anchors before they become invalid Markdown."""
    anchors = soup.find_all("a", href=True)
    nested = [(a, child) for a in anchors if (child := a.find("a", href=True))]
    if not nested:
        return
    origin = normalize_url(base_url)
    linked = {
        str(a["href"])
        for a in anchors
        if not a.find("a", href=True) and (a.get_text(strip=True) or a.find("img", src=True))
    }
    for outer, inner in nested:
        if outer.parent is None:
            continue
        href, target = str(outer["href"]), str(inner["href"])
        if outer.find_parent(["code", "pre"]) or not all(
            url.startswith("mailto:") or normalize_url(url) for url in (href, target)
        ):
            continue
        children = outer.find_all("a", href=True)
        # Some report titles were stripped, leaving a chain of open links
        # inside empty 《》. Keep the following sentences outside the titles.
        if all(_empty_download_title(a, origin) for a in (outer, *children)):
            for anchor in (outer, *children):
                link = soup.new_tag("a", href=anchor["href"])
                link.string = "文件"
                anchor.insert_before(link)
                linked.add(str(anchor["href"]))
                anchor.unwrap()
            continue
        if href == target and all(child["href"] == href for child in children):
            for child in children:
                if child.get("title") and not outer.get("title"):
                    outer["title"] = child["title"]
                child.unwrap()
            continue
        if not inner.get_text(strip=True) and not inner.find("img", src=True):
            continue

        prefix, separate = _leading_caption(outer, inner)
        caption = "".join(node.get_text() for node in prefix)
        link = soup.new_tag("a", href=href)
        if outer.get("title"):
            link["title"] = outer["title"]
        if re.search(r"[^\W\d_]", caption) or (prefix and prefix[-1].name == "img"):
            prefix[0].insert_before(link)
            for node in prefix:
                link.append(node.extract())
            if separate:
                link.insert_after(" ")
            linked.add(href)
        elif (
            href not in linked
            and href.startswith(("https://", "http://"))
            and same_origin(href, origin)
            and document_asset_url(href)
        ):
            # Old templates can wrap a campus download in an unlabelled
            # link to an unrelated publisher. Retain an unnamed local file
            # once, without borrowing the inner file's name.
            link.string = "文件"
            outer.insert_after("（另附", link, "）")
            linked.add(href)
        outer.unwrap()


def _plain_bold(node: Tag) -> bool:
    text = node.get_text(strip=True)
    return (
        set(node.attrs) <= {"class", "style"}
        and not _BOLD_LAYOUT_STYLE.search(node.get("style", ""))
        and any(char.isalnum() for char in text)
        and not any(char in text for char in "<>[]`")
        and all(
            child.name == "span"
            and not child.has_attr("data-latex")
            and not _BOLD_LAYOUT_STYLE.search(child.get("style", ""))
            for child in node.find_all(True)
        )
    )


def _inline_content(
    siblings: Iterable[Tag | NavigableString], *, before: bool
) -> Iterator[Tag | NavigableString]:
    for sibling in siblings:
        if isinstance(sibling, Comment):
            continue
        if isinstance(sibling, Tag) and sibling.name in _TRANSPARENT_INLINE:
            children = reversed(sibling.contents) if before else sibling.children
            yield from _inline_content(children, before=before)
        elif sibling:
            yield sibling


def _inline_neighbor(node: Tag, *, before: bool) -> Tag | NavigableString | None:
    # Some editor wrappers disappear from Markdown. Follow the same inline
    # direction through them before deciding whether a run is separate.
    while True:
        siblings = node.previous_siblings if before else node.next_siblings
        neighbor = next(_inline_content(siblings, before=before), None)
        if neighbor is not None:
            return neighbor
        if node.parent is None or node.parent.name not in _TRANSPARENT_INLINE:
            return None
        node = node.parent


def _adjacent_text_char(node: Tag | NavigableString | None, *, before: bool) -> str:
    if type(node) is not NavigableString:
        return ""
    return node[-1] if before else node[0]


def _closed_bold_edge(edge: str, adjacent: str) -> bool:
    # CommonMark cannot open or close emphasis around punctuation pressed up
    # against unformatted word text on the outside of the delimiter.
    return not (
        adjacent
        and (edge in punctuation or category(edge).startswith("P"))
        and not adjacent.isspace()
        and adjacent not in punctuation
        and not category(adjacent).startswith("P")
    )


def _safe_bold_footnote(node: Tag) -> bool:
    bold = node.find_parent(_BOLD_TAGS)
    if (
        bold is None
        or _inline_neighbor(node, before=False) is not None
        or bold.find_parent(_BOLD_TAGS)
        or any(
            child.name != "sup" and child.name not in _TRANSPARENT_INLINE
            for child in bold.find_all(True)
        )
    ):
        return False
    # The closing caret is punctuation. Keep the emphasis boundary stable.
    following = _inline_neighbor(bold, before=False)
    return not isinstance(following, Tag) and _closed_bold_edge(
        "^", _adjacent_text_char(following, before=False)
    )


def _could_be_title_row(block: Tag) -> bool:
    """Leave ambiguous headerless first rows to the publication reader."""
    cell = block if block.name == "td" else block.find_parent("td")
    row = cell.find_parent("tr") if cell else None
    table = row.find_parent("table") if row else None
    if not table or table.find("tr") is not row:
        return False
    cells = row.find_all(["td", "th"], recursive=False)
    return bool(cells) and all(
        item.name == "td" and item.find(_BOLD_TAGS) is not None for item in cells
    )


def _join_adjacent_bold(soup: BeautifulSoup) -> None:
    """Keep one Markdown delimiter pair around adjacent source emphasis."""
    # Only the conversion DOM changes. Move existing children and any authored
    # inline whitespace instead of inserting separators or flattening tags.
    protected_blocks = {}
    seen = set()
    for first in soup.find_all(_BOLD_TAGS):
        if (
            id(first) in seen
            or first.parent is None
            or first.find_parent(_BOLD_TAGS | _VERBATIM_TAGS)
        ):
            continue
        run = [(first, [])]
        right = first.next_sibling
        while right is not None:
            gap = []
            while type(right) is NavigableString and all(char in " \t\xa0\u3000" for char in right):
                gap.append(right)
                right = right.next_sibling
            if not isinstance(right, Tag) or right.name not in _BOLD_TAGS:
                break
            seen.add(id(right))
            run.append((right, gap))
            right = right.next_sibling
        # Shortening only part of a delimiter run can expose new literal stars.
        if len(run) < 2 or any(
            node.attrs != first.attrs or not _plain_bold(node) for node, _ in run
        ):
            continue
        before = _inline_neighbor(first, before=True)
        after = _inline_neighbor(run[-1][0], before=False)
        if any(isinstance(node, Tag) and node.name in _BOLD_TAGS for node in (before, after)):
            # Editing only the part of an emphasis run inside an editor wrapper
            # can change how the reader pairs all of its delimiters.
            continue
        block = first.find_parent(_TEXT_BLOCKS) or first.parent
        # Bare URLs and italic delimiters can interact with a bold run across
        # source elements. Leave those blocks as authored.
        block_key = id(block)
        if block_key not in protected_blocks:
            protected_blocks[block_key] = bool(
                _BARE_LINK.search(block.get_text())
                or block.find(["em", "i"])
                or _could_be_title_row(block)
            )
        if protected_blocks[block_key]:
            continue
        texts = [node.get_text() for node, _ in run]
        # The reader already separates adjacent Han words and bilingual
        # labels when the source has no space. Keep that reading boundary.
        if any(
            not gap
            and left_text[-1].isalpha()
            and right_text[0].isalpha()
            and len(left_text.strip()) > 1
            and len(right_text.strip()) > 1
            and _HAN_CHARACTER.search(left_text[-1] + right_text[0])
            for left_text, right_text, (_, gap) in zip(texts, texts[1:], run[1:])
        ):
            continue
        if not _closed_bold_edge(
            texts[0].lstrip()[0], _adjacent_text_char(before, before=True)
        ) or not _closed_bold_edge(
            texts[-1].rstrip()[-1], _adjacent_text_char(after, before=False)
        ):
            continue
        for node, gap in run[1:]:
            first.extend([child.extract() for child in (*gap, *node.contents)])
            node.extract()


def _editor_typography_span(node: Tag) -> bool:
    return (
        node.name == "span"
        and set(node.attrs) <= {"lang", "xml:lang", "style"}
        and all(
            ":" in declaration
            and declaration.partition(":")[0].strip().lower()
            in {"color", "font-family", "font-size"}
            for declaration in node.get("style", "").split(";")
            if declaration.strip()
        )
    )


def _join_editor_bold_spans(soup: BeautifulSoup) -> None:
    """Consolidate complete bold labels split across typographic editor spans."""
    for paragraph in soup.find_all("p"):
        if (
            paragraph.find_parent(_BOLD_TAGS | _VERBATIM_TAGS | {"a"})
            or is_hidden(paragraph)
            or _BOLD_LAYOUT_STYLE.search(paragraph.get("style", ""))
        ):
            continue

        inline = list(_inline_content(paragraph.children, before=False))
        marks = [
            mark
            for mark in inline
            if isinstance(mark, Tag)
            and mark.name in _BOLD_TAGS
            and not mark.attrs
            and mark.parent is not None
            and mark.parent.name == "span"
            and (_plain_bold(mark) or (mark.get_text() == "/" and not mark.find(True)))
        ]
        if (
            len(marks) < 2
            or len(marks) != len(inline)
            or len({id(mark.parent) for mark in marks}) < 2
            or any(
                node.name not in _BOLD_TAGS and not _editor_typography_span(node)
                for node in paragraph.find_all(True)
            )
        ):
            continue

        parts = [mark.get_text() for mark in marks]
        text = "".join(parts)
        if (
            "*" in text
            or _BARE_LINK.search(text)
            or not _HAN_CHARACTER.search(text)
            or any(part != part.strip() for part in parts)
            or any(
                left[-1].isalpha() and right[0].isalpha() for left, right in zip(parts, parts[1:])
            )
        ):
            continue

        cell = paragraph.find_parent(["td", "th"])
        if cell is not None:
            # Keep the separator between the labels outside the bold runs.
            # A single strong node can make the reader infer a header here.
            if (
                cell.name == "td"
                and _could_be_title_row(paragraph)
                and len(parts) == 3
                and parts[1] == "/"
                and all(
                    _HAN_CHARACTER.fullmatch(char) for part in (parts[0], parts[2]) for char in part
                )
            ):
                marks[1].unwrap()
            continue
        if "/" in parts or not _EDITOR_BOLD_NUMBER.fullmatch(parts[0]):
            continue

        for mark in marks:
            mark.unwrap()
        strong = soup.new_tag("strong")
        strong.extend([child.extract() for child in list(paragraph.contents)])
        paragraph.append(strong)


def _strip_noise(soup: BeautifulSoup, strip_selectors: tuple[str, ...]) -> None:
    for selector in [*_NOISE_SELECTORS, *strip_selectors]:
        for node in soup.select(selector):
            parent = node.parent
            node.decompose()
            # Dropping a counter widget leaves a husk line like
            # ``2026-07-06 | 查看:``; remove the wrapping element when nothing
            # but counter/date residue remains.
            if (
                parent is not None
                and parent.name in {"p", "div", "span"}
                and parent.find(["a", "img"]) is None
                and len(parent.get_text(strip=True)) <= 30
                and _COUNTER_LINE.match(parent.get_text(strip=True))
            ):
                parent.decompose()


_TABLE_LAYOUT_WRAPPERS = {
    "b",
    "br",
    "center",
    "div",
    "em",
    "font",
    "i",
    "o:p",
    "p",
    "span",
    "strong",
    "sub",
    "sup",
    "table",
    "u",
}
_PLAIN_TABLE_TAGS = _TABLE_LAYOUT_WRAPPERS | {
    "col",
    "colgroup",
    "tbody",
    "td",
    "tfoot",
    "th",
    "thead",
    "tr",
}


def _contains_only_tables(node: Tag) -> bool:
    """Return whether a wrapper contains only whitespace and tables."""
    found_table = False
    stack = [node]
    while stack:
        parent = stack.pop()
        for child in parent.contents:
            if isinstance(child, Comment):
                continue
            if isinstance(child, NavigableString):
                if child.strip():
                    return False
                continue
            if not isinstance(child, Tag):
                return False
            if child.name == "table":
                found_table = True
                continue
            if child.name not in _TABLE_LAYOUT_WRAPPERS:
                return False
            stack.append(child)

    return found_table


def _rectangular_table_rows(table: Tag) -> list[list[Tag]]:
    """An inferred GFM header must never truncate a wider body row."""
    rows = [row.find_all(["td", "th"], recursive=False) for row in table.find_all("tr")]
    if not rows or len(rows[0]) < 2 or any(len(row) != len(rows[0]) for row in rows):
        return []
    if any(
        cell.get("colspan", "1") != "1" or cell.get("rowspan", "1") != "1"
        for row in rows
        for cell in row
    ):
        return []
    return rows


_TABLE_PARAGRAPH_TAGS = {
    "a",
    "b",
    "del",
    "em",
    "font",
    "i",
    "img",
    "p",
    "s",
    "small",
    "span",
    "strong",
    "sub",
    "sup",
    "u",
}
_TABLE_PARAGRAPH_SYNTAX = re.compile(
    r"[|`$]|</?[a-z]|<!|&(?:newline|#(?:0*(?:10|13)|x0*[ad]));", re.IGNORECASE
)


def _table_paragraphs(soup: BeautifulSoup) -> set[int]:
    """Select the paragraphs in simple prose cells."""
    selected = set()
    for table in soup.find_all("table"):
        if (
            table.find(["table", "caption"])
            or table.find_parent(_BOLD_TAGS | _VERBATIM_TAGS | {"a", "dd", "dt", "li", "table"})
            or is_hidden(table)
        ):
            continue
        rows = _rectangular_table_rows(table)
        if len(rows) < 2 or _TABLE_PARAGRAPH_SYNTAX.search(table.get_text()):
            continue
        for row in rows:
            if is_hidden(row[0].parent):
                continue
            for cell in row:
                if (
                    cell.name != "td"
                    or cell.find_parent("thead")
                    or is_hidden(cell)
                    or _BOLD_LAYOUT_STYLE.search(cell.get("style", ""))
                ):
                    continue
                paragraphs = cell.find_all(recursive=False)
                if len(paragraphs) < 2 or any(
                    paragraph.name != "p" or not paragraph.get_text(strip=True)
                    for paragraph in paragraphs
                ):
                    continue
                if any(
                    text.strip()
                    for text in cell.find_all(string=True, recursive=False)
                    if not isinstance(text, Comment)
                ):
                    continue
                if cell.select_one("[data-latex], .katex, .MathJax") or any(
                    node.name not in _TABLE_PARAGRAPH_TAGS
                    or (node.name == "p" and node.parent is not cell)
                    or is_hidden(node)
                    or _BOLD_LAYOUT_STYLE.search(node.get("style", ""))
                    for node in cell.find_all(True)
                ):
                    continue
                selected.update(id(paragraph) for paragraph in paragraphs)
    return selected


def _anonymous_only_child(wrapper: Tag, name: str) -> Tag | None:
    children = wrapper.find_all(recursive=False)
    if (
        wrapper.attrs
        or len(children) != 1
        or children[0].name != name
        or any(
            text.strip()
            for text in wrapper.find_all(string=True, recursive=False)
            if not isinstance(text, Comment)
        )
    ):
        return None
    return children[0]


def _photo_caption_row(photo: Tag, caption: Tag) -> bool:
    images = photo.find_all("img", limit=2)
    return (
        len(images) == 1
        and bool(images[0].get("src"))
        and not photo.get_text(strip=True)
        and caption.find("img") is None
        and any(
            anchor.get("href") and anchor.get_text(strip=True) for anchor in caption.find_all("a")
        )
    )


def _remove_photo_table_spacers(soup: BeautifulSoup) -> None:
    """Drop the two blank editor rows repeated between photo and caption rows."""
    for table in soup.find_all("table"):
        if table.find_parent({"table", "form", "a", *_VERBATIM_TAGS}) or table.find(
            {"table", "caption", "thead", "tfoot", "form", "input", "select", "button", "textarea"}
        ):
            continue
        rows = table.find_all(recursive=False)
        if rows and rows[0].name == "colgroup":
            columns = rows[0].find_all(recursive=False)
            if (
                "span" in rows[0].attrs
                or len(columns) != 2
                or any(col.name != "col" or "span" in col.attrs for col in columns)
            ):
                continue
            rows = rows[1:]
        if len(rows) == 1 and rows[0].name == "tbody":
            rows = rows[0].find_all(recursive=False)
        if len(rows) < 7 or len(rows) % 3 != 1 or any(row.name != "tr" for row in rows):
            continue
        cells = [row.find_all(recursive=False) for row in rows]
        if any(
            len(row) != 2
            or any(cell.name != "td" or {"rowspan", "colspan"} & cell.attrs.keys() for cell in row)
            for row in cells
        ):
            continue
        if not all(_photo_caption_row(*row) for row in cells[::3]):
            continue
        spacers = []
        for index, (row, pair) in enumerate(zip(rows, cells, strict=True)):
            if index % 3 == 0:
                continue
            breaks = [_anonymous_only_child(cell, "br") for cell in pair]
            if (
                row.attrs
                or any(text.strip() for text in row.find_all(string=True, recursive=False))
                or any(br is None or br.attrs for br in breaks)
            ):
                break
            spacers.append(row)
        else:
            for row in spacers:
                row.decompose()


def _merged_definition_table_fits_gfm(table: Tag) -> bool:
    """Check the grid that the reader can restore from the archived spans."""
    if (
        table.find(["th", "thead", "tfoot"])
        or table.find("a", href=True)
        or is_hidden(table)
        or not table.get_text(strip=True)
    ):
        return False

    rows: list[list[tuple[int, int]]] = []
    for tr in table.find_all("tr"):
        cells = []
        for td in tr.find_all("td", recursive=False):
            rowspan, colspan = (str(td.get(attr, "1")) for attr in ("rowspan", "colspan"))
            if not all(re.fullmatch(r"[1-9][0-9]{0,2}", span) for span in (rowspan, colspan)):
                return False
            cells.append((int(rowspan), int(colspan)))
        if not cells:
            return False
        rows.append(cells)
    if len(rows) < 2:
        return False

    # markdownify sets the GFM width from the first row and pads each colspan.
    # The reader restores spans only if the full grid agrees with that width.
    width = sum(colspan for _, colspan in rows[0])
    if not 2 <= width <= 128:
        return False
    occupied_until = [0] * width
    for index, cells in enumerate(rows):
        column = 0
        for rowspan, colspan in cells:
            while column < width and occupied_until[column] > index:
                column += 1
            end = column + colspan
            if (
                end > width
                or index + rowspan > len(rows)
                or any(occupied > index for occupied in occupied_until[column:end])
            ):
                return False
            occupied_until[column:end] = [index + rowspan] * colspan
            column = end
        if any(occupied <= index for occupied in occupied_until):
            return False
    return True


def _join_numbered_table_headings(table: Tag) -> None:
    """Keep a separately styled column number inside the same bold heading."""
    cell = table.find("td")
    if cell is None or not _could_be_title_row(cell):
        return
    for cell in table.tr.find_all("td", recursive=False):
        # An Office export can put the label and its number in two font
        # spans. Two adjacent emphasis runs would leave four literal stars.
        paragraph = cell.find("p", recursive=False)
        block = paragraph if len(cell.contents) == 1 and paragraph else cell
        if len(block.contents) != 2 or not all(
            isinstance(part, Tag)
            and part.name == "span"
            and set(part.attrs) <= {"class", "style"}
            and not _BOLD_LAYOUT_STYLE.search(part.get("style", ""))
            and len(part.contents) == 1
            and isinstance(part.contents[0], Tag)
            and part.contents[0].name in _BOLD_TAGS
            and _plain_bold(part.contents[0])
            for part in block.contents
        ):
            continue
        label, number = block.find_all(_BOLD_TAGS)
        if _HAN_CHARACTER.search(label.get_text()) and number.get_text().isdecimal():
            label.extend([child.extract() for child in list(number.contents)])
            number.parent.extract()


def _unwrap_definition_table_layouts(soup: BeautifulSoup) -> None:
    """Keep standalone data tables out of markdownify's definition indentation."""
    for layout in soup.find_all("dl"):
        dd = _anonymous_only_child(layout, "dd")
        if dd is None:
            continue
        table = _anonymous_only_child(dd, "table")
        if (
            table is None
            or table.find(["table", "caption", "img", *_VERBATIM_TAGS])
            or layout.find_parent(["a", "dt", "dd", "li", "table", "td", "th", *_VERBATIM_TAGS])
            or any(
                _anonymous_only_child(parent, "dl") is None for parent in layout.find_parents("dl")
            )
            or (
                len(_rectangular_table_rows(table)) < 2
                and not _merged_definition_table_fits_gfm(table)
            )
        ):
            continue
        first_row = table.find("tr", recursive=False)
        if first_row is not None and first_row.find_previous_sibling("colgroup") is not None:
            # HTML allows an implicit tbody after colgroup. markdownify only
            # adds a GFM header when the row is first among its siblings.
            following = first_row.find_next_siblings()
            tbody = soup.new_tag("tbody")
            first_row.insert_before(tbody)
            for row in [first_row, *following]:
                if row.name != "tr":
                    break
                tbody.append(row)
        _join_numbered_table_headings(table)
        dd.name = "div"
        layout.unwrap()


def _has_safe_isolated_table_context(cell: Tag, tables: list[Tag]) -> bool:
    for table in tables:
        if table.find_parent(["a", *_VERBATIM_TAGS]):
            return False
    table_descendants: set[int] = set()
    for table in tables:
        table_descendants.add(id(table))
        table_descendants.update(id(node) for node in table.find_all(True))
    return not any(
        node.name not in _TABLE_LAYOUT_WRAPPERS and id(node) not in table_descendants
        for node in cell.find_all(True)
    )


def _is_plain_table_emphasis(node: Tag) -> bool:
    if not node.attrs:
        return True
    if set(node.attrs) != {"style"}:
        return False
    properties = {
        declaration.split(":", 1)[0].strip().lower()
        for declaration in node.get("style", "").split(";")
        if ":" in declaration
    }
    return bool(properties) and properties <= {"font-weight", "mso-bidi-font-weight"}


def _repair_wrapped_article_tables(soup: BeautifulSoup) -> None:
    """Expose only isolated article tables hidden by non-table wrappers."""
    tables = list(soup.find_all("table"))
    processed_cells: set[int] = set()
    for table in tables:
        if table.find_parent("table"):
            continue
        cell = table.find_parent("td")
        if cell is None or cell.find_parent("table") or id(cell) in processed_cells:
            continue
        contained_tables = cell.find_all("table")
        if (
            not contained_tables
            or any(child.find_parent("table") for child in contained_tables)
            or any(len(_rectangular_table_rows(child)) < 2 for child in contained_tables)
            or not _has_safe_isolated_table_context(cell, contained_tables)
        ):
            continue
        processed_cells.add(id(cell))
        # Keep attributes such as align on a block wrapper while removing the
        # table-cell context that makes markdownify flatten its child tables.
        cell.name = "div"
        for child in contained_tables:
            first_row = child.find("tr")
            first_cell = first_row.find(["td", "th"], recursive=False) if first_row else None
            if first_cell is not None and _could_be_title_row(first_cell):
                for header_cell in first_row.find_all(["td", "th"], recursive=False):
                    for emphasis in list(header_cell.find_all(_BOLD_TAGS)):
                        if not emphasis.attrs:
                            emphasis.unwrap()
                    header_cell.name = "th"

    for table in tables:
        wrapper = table.find_parent(_BOLD_TAGS)
        if (
            wrapper is None
            or not _is_plain_table_emphasis(wrapper)
            or wrapper.find_parent(_BOLD_TAGS)
            or table.find_parent(["table", "td", "th", "a", *_VERBATIM_TAGS])
            or wrapper.find_all("table") != [table]
            or not _contains_only_tables(wrapper)
            or any(node.name not in _PLAIN_TABLE_TAGS for node in table.find_all(True))
        ):
            continue
        row_cells = _rectangular_table_rows(table)
        if (
            not row_cells
            or any(cell.name != "td" for cells in row_cells for cell in cells)
            or any(
                emphasis.attrs
                for cells in row_cells
                for cell in cells
                for emphasis in cell.find_all(_BOLD_TAGS)
            )
        ):
            continue
        # GFM table headers preserve the wrapper's emphasis and keep the
        # standalone table separate from an adjacent data table. The outer
        # emphasis already covered every cell, so consolidate it into one
        # pair per body cell instead of nesting authored emphasis.
        for row_index, cells in enumerate(row_cells):
            for cell in cells:
                for emphasis in list(cell.find_all(_BOLD_TAGS)):
                    emphasis.unwrap()
                if row_index == 0:
                    cell.name = "th"
                else:
                    bold = soup.new_tag("strong")
                    for child in list(cell.contents):
                        bold.append(child.extract())
                    cell.append(bold)
        wrapper.unwrap()


def _plain_table_italic_run(node: Tag, *, allow_terminal_break: bool) -> bool:
    """Check one editor italic span without mixed inline markup or authored stars."""
    if (
        node.name != "em"
        or node.attrs
        or len(node.contents) != 1
        or not isinstance(node.contents[0], Tag)
        or node.contents[0].name != "span"
        or "*" in node.get_text()
    ):
        return False

    descendants = list(node.descendants)
    spans = [child for child in descendants if isinstance(child, Tag) and child.name == "span"]
    breaks = [child for child in descendants if isinstance(child, Tag) and child.name == "br"]
    if any(set(span.attrs) - {"style"} or is_hidden(span) for span in spans):
        return False
    if any(isinstance(child, Tag) and child.name not in {"span", "br"} for child in descendants):
        return False
    return not breaks or (
        allow_terminal_break and len(breaks) == 1 and descendants[-1] is breaks[0]
    )


def _join_repeated_table_italics(soup: BeautifulSoup) -> None:
    """Keep adjacent editor italics together in merged table cells."""
    groups: list[list[Tag]] = []
    for node in soup.find_all("em"):
        parent = node.parent
        if not isinstance(parent, Tag):
            continue
        previous = node.previous_sibling
        if isinstance(previous, Tag) and previous.name == "em":
            continue

        cell = node.find_parent(["td", "th"])
        if cell is None:
            continue
        try:
            if int(cell.get("rowspan", "1")) < 2:
                continue
        except (TypeError, ValueError):
            continue

        ancestor = parent
        safe_context = True
        while ancestor is not cell:
            if ancestor.name in {"a", "table", *_VERBATIM_TAGS, "td", "th"} or is_hidden(ancestor):
                safe_context = False
                break
            if not isinstance(ancestor.parent, Tag):
                safe_context = False
                break
            ancestor = ancestor.parent
        if not safe_context:
            continue

        run = [node]
        sibling = node.next_sibling
        while isinstance(sibling, Tag) and sibling.name == "em":
            run.append(sibling)
            sibling = sibling.next_sibling
        if len(run) > 1 and all(
            _plain_table_italic_run(item, allow_terminal_break=index == len(run) - 1)
            for index, item in enumerate(run)
        ):
            groups.append(run)

    for run in groups:
        first = run[0]
        for sibling in run[1:]:
            for content in list(sibling.contents):
                first.append(content.extract())
            sibling.decompose()


def _flatten_news_layout(table: Tag) -> None:
    """Unwrap a prose cell, optionally followed by a single blank spacer row."""
    if table.find(["table", "caption", "th", "thead", "tfoot", "colgroup"]):
        return
    cells = table.find_all("td")
    if (
        len(cells) == 2
        and len(table.find_all("tr")) == 2
        and cells[0].parent is not cells[1].parent
    ):
        spacer = cells[1]
        if not spacer.get_text(strip=True) and all(tag.name == "br" for tag in spacer.find_all()):
            cells.pop()
    if len(cells) != 1 or len(cells[0].find_all("p", limit=2)) < 2:
        return
    if cells[0].has_attr("rowspan") or cells[0].has_attr("colspan"):
        return
    # Keep the children in source order, even in a malformed Word export.
    for node in table.find_all(["tbody", "tr", "td"]):
        node.unwrap()
    table.name = "div"


def _is_webplus_article_form(form: Tag) -> bool:
    # WebPlus sometimes pastes an entire news story into an anonymous form.
    # Only retain the static paragraph layout directly inside the article.
    parent = form.parent
    if (
        form.attrs
        or not parent
        or parent.name != "div"
        or "wp_articlecontent" not in parent.get("class", [])
        or any(is_hidden(node) for node in form.parents)
        or any(text.strip() for text in form.find_all(string=True, recursive=False))
    ):
        return False
    paragraphs = form.find_all(recursive=False)
    if (
        any(p.name != "p" for p in paragraphs)
        or sum(bool(p.get_text(strip=True)) for p in paragraphs) < 2
    ):
        return False
    return all(
        node.name in {"p", "span", "a", "img", "br", "b", "strong", "em", "i"}
        and not is_hidden(node)
        and not node.has_attr("contenteditable")
        and not node.has_attr("role")
        and not any(attr.startswith("on") for attr in node.attrs)
        for node in form.find_all(True)
    )


def _strip_forms(soup: BeautifulSoup) -> None:
    for form in soup.find_all("form"):
        if not form.parent:
            continue
        if _is_webplus_article_form(form):
            form.unwrap()
            continue
        # VSB wraps static articles in a form with this exact name. WebPlus
        # also embeds these exports between two one-cell layout tables.
        if form.attrs != {"name": "_newscontent_fromname"} or form.find(
            ["input", "select", "button", "textarea", "fieldset", "form"]
        ):
            form.decompose()
            continue
        outer = form.find_parent("table")
        # Broken exports can close v_news_content halfway through an article.
        # Keep its continuation but skip the date and previous/next navigation.
        if form.select_one(".v_news_content"):
            for child in form.find_all(recursive=False):
                if "date" in child.get("class", []) or (
                    (child.name == "a" or child.find("a"))
                    and re.match(r"^(?:上|下)一篇(?:[：:\s]|$)", child.get_text(" ", strip=True))
                ):
                    child.decompose()
        form.name = "div"
        for table in reversed(form.find_all("table")):
            _flatten_news_layout(table)
        if outer:
            _flatten_news_layout(outer)


def _prepare_soup(
    html: str,
    *,
    base_url: str,
    strip_selectors: tuple[str, ...],
) -> BeautifulSoup:
    soup = BeautifulSoup(_restore_escaped_tags(html), "html.parser")
    if "filetypeimages/icon_" in html.casefold():
        for image in soup.find_all("img"):
            if is_legacy_ueditor_attachment_icon(image, base_url):
                image.decompose()
    if "ueditor/themes/default/images/spacer.gif" in html.casefold() and "正在上传..." in html:
        for image in soup.find_all("img"):
            if is_bwc_ueditor_spacer(image, base_url):
                image.decompose()
    if "undefined" in html:
        for image in soup.find_all("img"):
            if is_vsb_undefined_image(image):
                image.attrs.pop("alt", None)
                image.attrs.pop("title", None)
    if re.search(r"(?i)(?:_fcksavedurl|oldsrc)\s*=", html):
        _strip_broken_wcm_document_fields(soup, base_url)
        _restore_wcm_download_icons(soup, base_url)
        _clean_nested_wcm_citation_titles(soup)
        _strip_wcm_image_attribute_residue(soup)
    if "&lt;" in html and "oldsrc" in html.lower():
        _restore_wcm_images(soup)
    _inline_pdf_viewers(soup, base_url)
    for node in soup.find_all(["script", "style", "noscript"]):
        node.decompose()
    _strip_forms(soup)
    _replace_players(soup, base_url)
    _replace_videos(soup, base_url)
    _unwrap_headings_with_paragraph_images(soup)
    _drop_empty_headings(soup)
    _strip_noise(soup, strip_selectors)
    _strip_paragraph_layout_whitespace(soup)
    return soup


_NOTICE_PRE_INDENT = re.compile(r"^(?:[ \t\xa0]*\u3000){2}")
_NOTICE_PRE_SIGNATURE = re.compile(r"[\u3400-\u9fff]{2,40}学院(?:委员会)?")
_NOTICE_PRE_DATE = re.compile(
    r"[〇○零一二三四五六七八九]{4}年(?:元|[一二三四五六七八九十]{1,2})月"
    r"[一二三四五六七八九十]{1,3}日"
)
_NOTICE_APPOINTMENT_LINES = (
    r"[\u3400-\u9fff、，]{1,28}党总支[\u3400-\u9fff、，]{1,28}：",
    r"经[\u3400-\u9fff]{1,28}党委会议研究，同意[\u3400-\u9fff]{1,32}选举结果：",
    r"[\u3400-\u9fff]{1,24}任[\u3400-\u9fff]{1,30}书记。",
    r"特此通知。",
    r"中共[\u3400-\u9fff]{2,20}大学",
)


def _plain_notice_pre(node: Tag | NavigableString | None) -> str | None:
    if not isinstance(node, Tag) or node.name != "pre" or node.attrs:
        return None
    if not node.contents:
        return ""
    if len(node.contents) == 1 and type(node.contents[0]) is NavigableString:
        return str(node.contents[0])
    return None


def _next_notice_footer_node(node: Tag) -> Tag | NavigableString | None:
    return next(
        (
            sibling
            for sibling in node.next_siblings
            if type(sibling) is not NavigableString or sibling.strip()
        ),
        None,
    )


def _restore_notice_attachment(node: Tag) -> bool:
    # The live FCKeditor href and its oldsrc must agree on the original local
    # Word path. The stale _fcksavedurl is not a download destination.
    if node.name != "pre" or node.attrs or len(node.contents) != 2:
        return False
    prefix, link = node.contents
    if (
        type(prefix) is not NavigableString
        or prefix.strip() != "附："
        or not isinstance(link, Tag)
        or link.name != "a"
        or len(link.contents) != 1
        or type(link.contents[0]) is not NavigableString
        or not re.fullmatch(r"关于[\u3400-\u9fff]{1,32}任职的通知", link.contents[0].strip())
        or is_hidden(link)
        or _next_notice_footer_node(node) is not None
    ):
        return False
    href = link.get("href", "")
    if href != link.get("oldsrc") or not re.fullmatch(
        r"/_upload/article/files/(?:[a-zA-Z0-9_-]+/)*[a-zA-Z0-9][a-zA-Z0-9_.-]*\.doc",
        href,
    ):
        return False
    node.name = "p"
    return True


def _restore_appointment_notice_text(signature: Tag) -> None:
    # All five lines must belong to one notice. Leave any excerpts or mixed
    # markup intact, even when the terminal attachment was recognizable.
    prefix = [
        node
        for node in reversed(list(signature.previous_siblings))
        if type(node) is not NavigableString or node.strip()
    ]
    if len(prefix) not in {6, 7}:
        return
    lines = [_plain_notice_pre(node) for node in prefix]
    if any(line is None for line in lines):
        return
    body = [
        (node, line.strip())
        for node, line in zip(prefix, lines, strict=True)
        if line and line.strip()
    ]
    if len(body) != len(_NOTICE_APPOINTMENT_LINES) or not all(
        re.fullmatch(pattern, line)
        for pattern, (_, line) in zip(_NOTICE_APPOINTMENT_LINES, body, strict=True)
    ):
        return
    for node, line in zip(prefix, lines, strict=True):
        if line and line.strip():
            node.name = "p"
            node.string = line.strip()
        else:
            node.decompose()


def _unwrap_notice_imprint(table: Tag, signature: str) -> None:
    if table.find(lambda tag: tag.name not in {"tbody", "tr", "td", "pre"} or is_hidden(tag)):
        return
    rows = table.find_all("tr", limit=4)
    if len(rows) != 3:
        return
    marks = []
    for row in rows:
        cells = row.find_all("td", recursive=False, limit=2)
        if len(cells) != 1 or {"rowspan", "colspan"} & cells[0].attrs.keys():
            return
        cell = cells[0]
        mark = cell.find("pre", recursive=False)
        if mark is None or any(
            child is not mark and (type(child) is not NavigableString or child.strip())
            for child in cell.contents
        ):
            return
        line = (_plain_notice_pre(mark) or "").strip()
        if not line or "\n" in line or "\r" in line:
            return
        marks.append((mark, line))
    if (
        re.match(r"主题词\s*[：:]\s*\S", marks[0][1])
        and re.match(r"抄\s*送\s*[：:]\s*\S", marks[1][1])
        and marks[2][1].startswith(signature)
        and re.fullmatch(
            r"\s*[0-9]{4}年[0-9]{1,2}月[0-9]{1,2}日印发",
            marks[2][1][len(signature) :],
        )
    ):
        for mark, _ in marks:
            mark.unwrap()


def _restore_notice_footer(soup: BeautifulSoup) -> None:
    """Restore the legacy WebPlus imprint whose padding was encoded with pre tags."""
    for editor in soup.select(".wp_articlecontent > div.Custom_UnionStyle"):
        if is_hidden(editor) or editor.find_parent({"a", "table", *_VERBATIM_TAGS}):
            continue
        for signature in editor.find_all("pre", recursive=False):
            first = _plain_notice_pre(signature)
            if (
                not first
                or not _NOTICE_PRE_INDENT.match(first)
                or not _NOTICE_PRE_SIGNATURE.fullmatch(first.strip())
            ):
                continue
            date = _next_notice_footer_node(signature)
            second = _plain_notice_pre(date)
            if (
                not isinstance(date, Tag)
                or not second
                or not _NOTICE_PRE_INDENT.match(second)
                or not _NOTICE_PRE_DATE.fullmatch(second.strip())
            ):
                continue
            signature.name = date.name = "p"
            signature.string = first.strip()
            date.string = second.strip()
            next_node = _next_notice_footer_node(date)
            while (
                isinstance(next_node, Tag)
                and (text := _plain_notice_pre(next_node)) is not None
                and not text.strip()
            ):
                blank = next_node
                next_node = _next_notice_footer_node(blank)
                blank.decompose()
            if (
                isinstance(next_node, Tag)
                and next_node.name == "table"
                and not is_hidden(next_node)
            ):
                _unwrap_notice_imprint(next_node, first.strip())
            if (
                isinstance(next_node, Tag)
                and first.strip().endswith("学院委员会")
                and _restore_notice_attachment(next_node)
            ):
                _restore_appointment_notice_text(signature)


_EMPTY_ATTACHMENT_MEDIA_SUFFIXES = {
    ".avi",
    ".m4a",
    ".mkv",
    ".mov",
    ".mp3",
    ".mp4",
    ".ogg",
    ".wav",
    ".webm",
}


def _attachment_node_hidden(node: Tag) -> bool:
    if is_hidden(node):
        return True
    style = re.sub(r"\s+", "", str(node.get("style") or "")).casefold()
    return bool(
        re.search(
            r"(?:^|;)(?:display:none|visibility:hidden)(?:!important)?(?:;|$)",
            style,
        )
    )


def _attachment_node_visible(node: Tag) -> bool:
    return not _attachment_node_hidden(node) and not any(
        isinstance(parent, Tag) and _attachment_node_hidden(parent) for parent in node.parents
    )


def _public_document_target(raw: str, base_url: str) -> str:
    try:
        raw_parts = urlsplit(urljoin(base_url, raw.strip()))
    except (UnicodeError, ValueError):
        return ""
    if raw_parts.username is not None or raw_parts.password is not None or raw_parts.fragment:
        return ""
    normalized = normalize_url(raw, base_url)
    if not normalized or not same_origin(normalized, base_url):
        return ""
    try:
        parts = urlsplit(normalized)
    except ValueError:
        return ""
    if (
        parts.username is not None
        or parts.password is not None
        or parts.fragment
        or not document_asset_url(normalized)
        or splitext(parts.path.casefold())[1] in _EMPTY_ATTACHMENT_MEDIA_SUFFIXES
    ):
        return ""
    return normalized


def _has_competing_attachment_link(
    anchor: Tag,
    normalized: str,
    base_url: str,
    candidate_ids: set[int],
) -> bool:
    context = anchor.find_parent(["dd", "li", "p", "td", "th"])
    direct_children_only = False
    if context is None:
        if not isinstance(anchor.parent, Tag) or anchor.parent.name != "div":
            return False
        context = anchor.parent
        direct_children_only = True
    return any(
        other is not anchor
        and id(other) not in candidate_ids
        and (not direct_children_only or other.parent is context)
        and _attachment_node_visible(other)
        and (other.get_text(strip=True) or other.find("img") is not None)
        and normalize_url(str(other.get("href") or ""), base_url) != normalized
        for other in context.find_all("a", href=True)
    )


def _restore_empty_attachment_links(soup: BeautifulSoup, base_url: str) -> None:
    """Give visible, same-origin UEditor document anchors a generic label."""
    if not base_url:
        return

    candidates = [
        anchor
        for anchor in soup.find_all("a", class_="ke-insertfile", href=True)
        if not anchor.get_text(strip=True) and anchor.find("img") is None
    ]
    if not candidates:
        return
    candidate_ids = {id(anchor) for anchor in candidates}

    base = normalize_url(base_url, base_url)
    if not base:
        return

    existing = {
        normalized
        for anchor in soup.find_all("a", href=True)
        if _attachment_node_visible(anchor)
        and (anchor.get_text(strip=True) or anchor.find("img") is not None)
        if (normalized := normalize_url(str(anchor.get("href") or ""), base))
    }
    restored: set[str] = set()
    for anchor in candidates:
        if (
            not _attachment_node_visible(anchor)
            or anchor.get_text(strip=True)
            or anchor.find("img") is not None
        ):
            continue
        normalized = _public_document_target(str(anchor.get("href") or ""), base)
        if (
            not normalized
            or normalized in existing
            or normalized in restored
            or _has_competing_attachment_link(anchor, normalized, base, candidate_ids)
        ):
            continue
        anchor.append("附件")
        restored.add(normalized)


def _restore_verified_sudyfile_links(
    soup: BeautifulSoup,
    base_url: str,
    verified_attachment_titles: Mapping[str, str],
) -> None:
    """Add labels only for same-source files verified by publication spooling."""
    base = normalize_url(base_url, base_url)
    if not base:
        return
    verified = {
        normalize_url(url, base): title
        for url, title in verified_attachment_titles.items()
        if normalize_url(url, base) and title
    }
    candidates = [
        anchor
        for anchor in soup.find_all("a", href=True, attrs={"sudyfile-attr": True})
        if not anchor.get_text(strip=True)
        and anchor.find("img") is None
        and anchor.find(True) is None
    ]
    candidate_ids = {id(anchor) for anchor in candidates}
    existing = {
        normalized
        for anchor in soup.find_all("a", href=True)
        if _attachment_node_visible(anchor)
        and (anchor.get_text(strip=True) or anchor.find("img") is not None)
        if (normalized := normalize_url(str(anchor.get("href") or ""), base))
    }
    restored: set[str] = set()
    for anchor in candidates:
        if not _attachment_node_visible(anchor):
            continue
        match = _SUDYFILE_TITLE.search(str(anchor.get("sudyfile-attr") or ""))
        if match is None:
            continue
        target = _public_document_target(str(anchor.get("href") or ""), base)
        title = verified.get(target)
        if (
            not target
            or title != match.group(1).strip()
            or target in existing
            or target in restored
            or _has_competing_attachment_link(anchor, target, base, candidate_ids)
        ):
            continue
        anchor.append(title)
        restored.add(target)


def image_source_urls(
    html: str,
    *,
    strip_selectors: tuple[str, ...] = (),
    base_url: str = "",
) -> tuple[str, ...]:
    """Return image sources from the same normalized DOM used by conversion."""

    if not html or not html.strip():
        return ()
    soup = _prepare_soup(
        html,
        base_url=base_url,
        strip_selectors=strip_selectors,
    )
    result: list[str] = []
    seen: set[str] = set()
    for image in soup.find_all("img"):
        source_url = normalize_url(image_source_candidate(image), base_url)
        if source_url and source_url not in seen:
            seen.add(source_url)
            result.append(source_url)
    return tuple(result)


def html_to_markdown(
    html: str,
    *,
    strip_selectors: tuple[str, ...] = (),
    base_url: str = "",
    image_sources: Mapping[str, str] | None = None,
    strict_image_sources: bool = False,
    verified_attachment_titles: Mapping[str, str] | None = None,
) -> str:
    if not html or not html.strip():
        return ""
    soup = _prepare_soup(
        html,
        base_url=base_url,
        strip_selectors=strip_selectors,
    )
    if verified_attachment_titles and "sudyfile-attr" in html:
        _restore_verified_sudyfile_links(soup, base_url, verified_attachment_titles)
    if "ke-insertfile" in html:
        _restore_empty_attachment_links(soup, base_url)
    _repair_nested_list_items(soup)
    if "Custom_UnionStyle" in html and "<pre" in html.lower():
        _restore_notice_footer(soup)
    if base_url:
        if "/webpic/" in html:
            _unwrap_migrated_icons(soup)
        if image_sources and "<pre" in html.lower():
            _restore_webplus_photo_blocks(soup, base_url, image_sources)
        _absolutize_images(
            soup,
            base_url,
            image_sources,
            strict_image_sources=strict_image_sources,
        )
        _absolutize_links(soup, base_url)
        _separate_nested_links(soup, base_url)
        if image_sources:
            _prepare_image_tables(soup)
    _replace_embedded_media(soup, base_url)
    _repair_wrapped_article_tables(soup)
    _unwrap_definition_table_layouts(soup)
    _remove_photo_table_spacers(soup)
    _join_adjacent_bold(soup)
    _join_editor_bold_spans(soup)
    _join_repeated_table_italics(soup)
    md = _ArticleConverter(
        heading_style="ATX",
        bullets="-",
        image_sources=image_sources or {},
        table_paragraphs=_table_paragraphs(soup),
    ).convert_soup(soup)
    md = re.sub(r"[ \t]+\n", "\n", md)
    return re.sub(r"\n{3,}", "\n\n", md).strip()
