"""Recover publisher labels for otherwise anonymous article downloads."""

import re
import unicodedata
from collections import Counter, defaultdict
from html import unescape
from pathlib import Path
from urllib.parse import unquote, urljoin, urlsplit

from bs4 import BeautifulSoup, Comment, NavigableString, Tag

from ..adapters.base import is_hidden
from ..canonicalize import document_asset_url, normalize_url
from ..extract import VSB_APPENDIX_ORDER, VSB_APPENDIX_TITLES, vsb_appendix_title, vsb_appendix_url
from ..models import ArticleDocument
from ..routing import SMILE_SOURCE_ID, is_smile_word_form
from .models import LocalObjectManifest
from .selection_report_titles import selection_report_titles

# Read the simple title record only. Never interpret a script, accept a path or
# take an extension from an editor field.
_STEM = re.compile(r"[\w +\-()（）【】《》，、]{1,60}")
_EDITOR_STEM = re.compile(r"[\w +\-()（）【】《》，、：“”]{1,60}")
_CONTEXT_STEM = re.compile(r"[\w +\-()（）【】《》]{1,40}")
_SCHEME_PREFIX = re.compile(r"^[a-z][a-z0-9+.-]*\s*:", re.I)
_TITLE = re.compile(
    r"\{\s*'title'\s*:\s*'([^']{1,100})\.(pdf|docx?|xlsx?|pptx?|zip|rar)'\s*\}", re.I
)
_GENERIC = re.compile(
    r"(?:附件|下载|点击下载|文件|download) *[0-9]*|con|prn|aux|nul|com\d|lpt\d", re.I
)
_CONTEXT_INSTRUCTION = re.compile(
    r"(?:请|需要|提前|自备|熟悉|充好|提交|下载|填写|点击|查看|详见|本文|以下为)"
)
_GROUP = re.compile(r"[0-9]{3,4}(?: *[（(][0-9]{1,2}[）)])?")
_RAR_CAPTION = re.compile(r"/userfiles/files/([^/\\]{1,60})\.(rar)", re.I)
_CODED_CAPTION = re.compile(r"[a-f\d_-]{16,}|[a-z]?\d[\d_()（） -]*|(?:fujian|wechatimg)\d+", re.I)
_CAPTION_INSTRUCTION = re.compile(
    r"^(?:请|点击|立即|下载|查看|详见|附件|文件|click\b|download\b|"
    r"(?:模板|材料|template|document|file)$)",
    re.I,
)
_TEMPLATE_CAPTION = re.compile(r"(?:\(模板\)|（模板）)$")
_GRADUATE_ARTICLE = re.compile(r"https?://gradschool\.ustc\.edu\.cn/article/[0-9]+")
_GRADUATE_UPLOAD = re.compile(
    r"https://gradschool\.ustc\.edu\.cn/static/upload/article/ueditor/[a-z0-9_/-]+\.rar", re.I
)
_GRADUATE_ARCHIVE_LABELS = {"Attachment.rar": "附件", "申请材料.rar": "申请材料"}
_FCK_UPLOAD = re.compile(
    r"/_upload/article/files/[a-f0-9]{2}/[a-f0-9]{2}/[a-f0-9]{28}/W0[0-9]{20}\.(pdf|doc)",
    re.I,
)
_FCK_FIELDS = {"_fcksavedurl", "a", "href", "oldsrc", "target"}
_FCK_FILE_TYPES = {"application/pdf": ".pdf", "application/msword": ".doc"}
_FAMILIES = ({".pdf"}, {".doc", ".docx"}, {".xls", ".xlsx"}, {".ppt", ".pptx"}, {".zip"}, {".rar"})


def _filename(link: Tag, title: str, suffix: str) -> str | None:
    editor_title = link.has_attr("sudyfile-attr")
    explicit_title = link.get("title")
    # The MBA site displays the original upload path beside a UUID URL.
    # Take only a single safe name when the stored file is also a RAR.
    if not editor_title:
        match = _RAR_CAPTION.fullmatch(link.get_text(strip=True))
        if explicit_title or not match or suffix.lower() != ".rar":
            return None
        label = ""
    else:
        match = _TITLE.fullmatch(str(link.get("sudyfile-attr", "")).strip())
        # A nested editor link labels its own file. The wrapper's own
        # text can still take precedence over the wrapper's editor title.
        label = "".join(
            text.strip() for text in link.strings if text.find_parent("a", href=True) is link
        )
    if not match:
        return None
    # Empty anchors are omitted from Markdown. Only recover a title there
    # when the two editor fields on the same anchor agree exactly.
    if explicit_title and (label or link.find(True) or explicit_title != f"{match[1]}.{match[2]}"):
        return None
    # Legacy Office objects can have a .doc storage name and a .docx title.
    # Compare only within the same product family and retain the verified suffix.
    ext = "." + match[2].lower()
    if not any(ext in family and suffix.lower() in family for family in _FAMILIES):
        return None
    stem = match[1].strip()
    if (
        not (_EDITOR_STEM if editor_title else _STEM).fullmatch(stem)
        or _SCHEME_PREFIX.match(unicodedata.normalize("NFKC", stem))
        or _GENERIC.fullmatch(stem)
        or re.search(r"[a-fA-F0-9]{12}", stem)
    ):
        return None
    if _GROUP.fullmatch(stem) and _STEM.fullmatch(title) and len(title) + len(stem) + 3 <= 60:
        if label and label != f"{match[1]}.{match[2]}":
            return None
        return f"{title} - {stem}{suffix}"
    if not any(c.isalpha() for c in stem) or (label and not _GENERIC.fullmatch(label)):
        return None
    return stem + suffix


def _safe_context(value: str) -> str | None:
    label = " ".join(value.replace("/", " ").split()).strip(" ：:，,。;；")
    extension = Path(label).suffix
    stem = label[: -len(extension)] if extension else label
    if (
        not _CONTEXT_STEM.fullmatch(stem)
        or _SCHEME_PREFIX.match(unicodedata.normalize("NFKC", stem))
        or _GENERIC.fullmatch(stem)
        or _CONTEXT_INSTRUCTION.search(stem)
        or re.search(r"[a-fA-F0-9]{12}", stem)
        or not any(c.isalpha() for c in stem)
        or (extension and not any(extension.lower() in family for family in _FAMILIES))
    ):
        return None
    return stem + extension


def _text_without_links(element: Tag) -> str:
    return " ".join(
        " ".join(str(text).split())
        for text in element.strings
        if not isinstance(text, Comment)
        if not any(parent.name == "a" for parent in text.parents)
        if not any(parent.name in {"script", "style"} for parent in text.parents)
        if str(text).strip()
    )


def _text_before_first_link(element: Tag) -> str:
    pieces = []
    for node in element.descendants:
        if isinstance(node, Tag) and node.name == "a":
            break
        if (
            isinstance(node, NavigableString)
            and not isinstance(node, Comment)
            and not any(parent.name in {"script", "style"} for parent in node.parents)
            and str(node).strip()
        ):
            pieces.append(" ".join(str(node).split()))
    return " ".join(pieces)


def _list_item(link: Tag) -> Tag | None:
    li = link.find_parent("li")
    if not li or li.find("li"):
        return None
    if not isinstance(li.parent, Tag) or li.parent.name not in {"ul", "ol"}:
        return None
    return li


def _safe_filename(label: str, suffix: str) -> str | None:
    extension = Path(label).suffix
    if extension:
        if extension.lower() != suffix.lower():
            return None
        stem = label[: -len(extension)]
    else:
        stem = label
    if (
        not _EDITOR_STEM.fullmatch(stem)
        or _GENERIC.fullmatch(stem)
        or _SCHEME_PREFIX.match(unicodedata.normalize("NFKC", stem))
        or re.search(r"[a-fA-F0-9]{12}", stem)
        or not any(c.isalpha() for c in stem)
    ):
        return None
    return stem + suffix


def _safe_link_name(link: Tag, suffix: str) -> str | None:
    if link.find("a"):
        return None
    label = " ".join(link.get_text(" ", strip=True).split())
    return _safe_filename(label, suffix)


def _fckeditor_filename(link: Tag, suffix: str) -> str | None:
    attrs = link.attrs
    href = str(attrs.get("href", ""))
    saved = str(attrs.get("_fcksavedurl", ""))
    if (
        attrs.get("a") != ""
        or attrs.get("oldsrc") != href
        or not (upload := _FCK_UPLOAD.fullmatch(href))
        or "." + upload[1].lower() != suffix.lower()
        or not re.fullmatch(r"[a-zA-Z]:\\[^/<>\x00-\x1f\x7f]{1,255}", saved)
        or link.find(True)
        or link.find_parent(("a", "code", "pre", "script", "style", "template", "noscript"))
        or any(is_hidden(node) for node in (link, *link.parents))
    ):
        return None

    # The saved Windows path is evidence only. Never return its directories.
    basename = saved.rsplit("\\", 1)[1]
    if Path(basename).suffix.lower() != suffix.lower():
        return None
    fields = attrs.keys() - _FCK_FIELDS
    endings = [key for key in fields if key.endswith("<")]
    if len(endings) != 1 or any(attrs[key] != "" for key in fields):
        return None
    ending = unescape(endings[0][:-1]).strip()
    if attrs.get("target") not in {None, "_blank", ending}:
        return None
    label = _safe_filename(ending, suffix)
    saved_name = _safe_filename(basename, suffix)
    if len(fields) == 1:
        if label and saved_name and label.casefold() == saved_name.casefold():
            return saved_name
        # HTML parsing case-folds attribute names. A conflicting Latin
        # caption cannot supply its original spelling from the attribute.
        return label if not re.search(r"[a-z]", Path(ending).stem, re.I) else None

    # Serialized attributes can be reordered. Only the saved basename
    # supplies word order, and every word must be visible in the broken tag.
    words = Path(basename).stem.casefold().split()
    if not saved_name or not words or ending.casefold() != words[-1]:
        return None
    prefix = (unescape(key).strip().casefold() for key in fields if key != endings[0])
    return saved_name if Counter([*prefix, ending.casefold()]) == Counter(words) else None


def _exact_caption_filename(link: Tag, url: str, suffix: str) -> str | None:
    suffix_key = suffix.lower()
    if (
        not any(suffix_key in family for family in _FAMILIES)
        or link.find_parent(("a", "dd", "dl", "dt", "li", "ol", "table", "td", "th", "tr", "ul"))
        or link.find(("a", "img", "script", "style"))
        or link.has_attr("hidden")
        or link.get("aria-hidden") == "true"
        or Path(urlsplit(url).path).suffix.lower() != suffix_key
    ):
        return None
    # Adjacent editor spans carry formatting. Keep the author's actual
    # spaces instead of introducing separators between those inline spans.
    label = link.get_text().strip()
    extension = Path(label).suffix
    if not extension:
        template = _TEMPLATE_CAPTION.search(label)
        if (
            suffix_key not in {".doc", ".docx"}
            or template is None
            or not any(c.isalpha() for c in label[: template.start()])
        ):
            return None
    if link.has_attr("title") and link["title"] != label:
        return None
    if link.has_attr("sudyfile-attr"):
        match = _TITLE.fullmatch(str(link["sudyfile-attr"]).strip())
        if not match or label != f"{match[1]}.{match[2]}":
            return None
    # Reject generated upload IDs even when a CMS copied them into the caption.
    # A space before the extension is padding, unlike spaces within the title.
    stem = label.removesuffix(extension).rstrip(" ")
    if _CODED_CAPTION.fullmatch(stem) or _CAPTION_INSTRUCTION.match(stem):
        return None
    return _safe_filename(stem + extension, suffix)


def _graduate_archive_filename(
    article: ArticleDocument,
    base: str,
    objects: list[LocalObjectManifest],
    anchors: list[Tag],
    captions: dict[str, str],
) -> tuple[str, str] | None:
    # These graduate notices give their single archive a generic role. The
    # article title supplies the subject only when the direct upload agrees.
    if (
        article.source_id != "gradschool"
        or not _GRADUATE_ARTICLE.fullmatch(article.url)
        or not _GRADUATE_ARTICLE.fullmatch(base)
        or urlsplit(article.url).path != urlsplit(base).path
    ):
        return None
    assets = [obj for obj in objects if obj.kind == "asset"]
    if len(assets) != 1:
        return None
    [asset] = assets
    source = asset.source_url or ""
    suffix = Path(asset.filename or "").suffix
    if (
        asset.sha256 not in captions
        or suffix.lower() != ".rar"
        or asset.content_type not in {"application/vnd.rar", "application/x-rar-compressed"}
        or not _GRADUATE_UPLOAD.fullmatch(source)
    ):
        return None
    documents = [
        (anchor, href)
        for anchor in anchors
        if (href := normalize_url(str(anchor["href"]).strip(), base)) and document_asset_url(href)
    ]
    if len(documents) != 1:
        return None
    [(anchor, href)] = documents
    if href != source or urljoin(base, str(anchor["href"]).strip()) != source:
        return None
    label = anchor.get_text().strip()
    role = _GRADUATE_ARCHIVE_LABELS.get(label)
    if (
        not role
        or anchor.get("title") != label
        or anchor.get("download")
        or anchor.get("aria-label", label) != label
        or anchor.has_attr("sudyfile-attr")
        or captions[asset.sha256] != Path(label).stem + suffix
    ):
        return None
    title = article.title.strip()
    filename = f"{title} - {role}{suffix}"
    # Preserve the publisher's em dash after checking the complete basename.
    if (
        not title
        or _CAPTION_INSTRUCTION.match(title)
        or not _safe_filename(filename.replace("—", "-"), suffix)
    ):
        return None
    return asset.sha256, filename


def _smile_form_names(
    article: ArticleDocument,
    soup: BeautifulSoup,
    by_url: dict[str, set[str]],
    suffixes: dict[str, str],
) -> dict[int, str]:
    """Use the quoted form caption, which can differ from the article title."""
    if article.source_id != SMILE_SOURCE_ID:
        return {}
    names: dict[int, str] = {}
    standalone: dict[str, set[str]] = defaultdict(set)
    split: list[tuple[int, str, str]] = []
    for paragraph in soup.select("p"):
        links = paragraph.select("a[href]")
        if not 1 <= len(links) <= 2 or paragraph.find(("script", "style", "img")):
            continue
        if is_hidden(paragraph) or any(is_hidden(t) for t in paragraph.parents):
            continue
        if any(is_hidden(t) for t in paragraph.find_all(True)):
            continue
        match = re.fullmatch(
            r"附件[0-9]{0,2}[:：][\w 〔〕]{0,32}《([^《》]{1,60})》[（(]点击下载(?:本通知及)?附件[）)]",
            paragraph.get_text(strip=True).replace("\u00a0", " ").replace(": ", ":"),
        )
        if not match or not (filename := _safe_filename(match[1], ".docx")):
            continue
        urls = [str(link["href"]) for link in links]
        if not all(is_smile_word_form(url, allow_http=True) for url in urls):
            continue
        owners = [by_url.get(normalize_url(url), set()) for url in urls]
        if any(len(values) != 1 for values in owners):
            continue
        digests = [next(iter(values)) for values in owners]
        if any(suffixes.get(digest) != ".docx" for digest in digests):
            continue
        labels = [link.get_text(strip=True) for link in links]
        if labels in (["点击下载附件"], ["点击下载本通知及附件"]):
            names[id(links[0])] = filename
            standalone[digests[0]].add(filename)
        elif labels == ["点击下载", "附件"] and digests[0] != digests[1]:
            split.append((id(links[0]), digests[1], filename))

    # Some split captions link the trailing word to the next document.
    # Resolve that ambiguity only with an independent caption for the same bytes.
    for first, other, filename in split:
        if len(standalone[other]) == 1 and filename not in standalone[other]:
            names[first] = filename
    return names


def _contextual_filename(link: Tag, suffix: str) -> str | None:
    dd = link.find_parent("dd")
    if dd and (dl := dd.find_parent("dl")):
        dt = dd.find_previous_sibling("dt")
        if not dt or dt.find_parent("dl") is not dl or dt.find_next_sibling("dd") is not dd:
            return None
        context = _safe_context(_text_without_links(dt))
        dt_links = dt.select("a[href]")
        if (
            dt.find("dl")
            or dd.find("dl")
            or len(dt_links) > 1
            or (
                dt_links
                and (
                    re.search(
                        r"\.(?:pdf|docx?|xlsx?|pptx?|zip|rar)(?:[?#]|$)",
                        str(dt_links[0]["href"]),
                        re.I,
                    )
                )
            )
        ):
            return None
        links = dd.select("a[href]")
        if link not in links:
            return None
        li = _list_item(link)
        in_list_item = bool(li and li.find_parent("dd") is dd)
        group_links = li.select("a[href]") if in_list_item else links
        label = _safe_link_name(link, suffix)
        context_extension = Path(context).suffix if context else ""
        detail = _safe_context(_text_before_first_link(li if in_list_item else dd))
        if context_extension:
            if context_extension.lower() != suffix.lower() or len(links) != 1 or detail:
                return None
            return context
        detail_extension = Path(detail).suffix if detail else ""
        if detail_extension:
            if detail_extension.lower() != suffix.lower() or len(group_links) != 1:
                return None
            return f"{context} - {detail}" if context else detail
        if detail and (not context or detail.casefold() != context.casefold()):
            context = f"{context} - {detail}" if context else detail
        if not context:
            return None
        if label is None:
            return f"{context}{suffix}" if len(group_links) == 1 else None
        if Path(label).stem.casefold() == context.casefold():
            return label
        return f"{context} - {label}"

    li = _list_item(link)
    if not li:
        return None
    context = _safe_context(_text_before_first_link(li))
    label = _safe_link_name(link, suffix)
    if not context or not label or Path(context).suffix:
        return None
    if Path(label).stem.casefold() == context.casefold():
        return label
    return f"{context} - {label}"


def _table_context_names(
    table: Tag,
    base_url: str,
    by_url: dict[str, set[str]],
    suffixes: dict[str, str],
) -> dict[int, str]:
    if table.find_parent("table"):
        return {}
    first_row = table.find("tr")
    if not first_row or first_row.find_parent("table") is not table:
        return {}
    headers = first_row.find_all(["td", "th"], recursive=False)
    if len(headers) < 2 or headers[0].get_text(" ", strip=True) not in {"版本", "学校"}:
        return {}
    row_kind = headers[0].get_text(" ", strip=True)
    try:
        if any(
            int(cell.get("rowspan", "1")) != 1 or int(cell.get("colspan", "1")) != 1
            for cell in headers
        ):
            return {}
    except ValueError:
        return {}

    rows = [row for row in table.find_all("tr") if row.find_parent("table") is table]
    if not rows or rows[0] is not first_row:
        return {}
    width = len(headers)
    header_names = [_safe_context(_text_without_links(cell)) for cell in headers]
    active_rowspans: dict[int, int] = {}
    row_key_counts: dict[str, int] = defaultdict(int)
    rows_by_label: dict[tuple[int, str], set[str]] = defaultdict(set)
    candidates: list[tuple[Tag, str, str, int]] = []
    for row_index, row in enumerate(rows[1:], start=1):
        cells = []
        column = 0
        try:
            for cell in row.find_all(["td", "th"], recursive=False):
                while active_rowspans.get(column, -1) >= row_index:
                    column += 1
                rowspan = int(cell.get("rowspan", "1"))
                colspan = int(cell.get("colspan", "1"))
                if (
                    not 1 <= rowspan <= len(rows) - row_index
                    or not 1 <= colspan <= width - column
                    or any(
                        active_rowspans.get(span_column, -1) >= row_index
                        for span_column in range(column, column + colspan)
                    )
                ):
                    return {}
                cells.append((cell, column, rowspan, colspan))
                if rowspan > 1:
                    for span_column in range(column, column + colspan):
                        active_rowspans[span_column] = row_index + rowspan - 1
                column += colspan
        except ValueError:
            return {}
        row_width = max(
            column,
            max(
                (index + 1 for index, last_row in active_rowspans.items() if last_row >= row_index),
                default=0,
            ),
        )
        if row_width != width:
            return {}

        first = next((entry for entry in cells if entry[1] == 0), None)
        if not first or first[2:] != (1, 1) or first[0].select("a[href]"):
            continue
        row_key = first[0].get_text(" ", strip=True)
        if row_kind == "版本":
            if not re.fullmatch(r"(?:\d{2}|\d{4})", row_key):
                continue
        elif not _safe_context(row_key):
            continue
        row_key_counts[row_key] += 1
        for cell, column, rowspan, colspan in cells:
            if (
                column == 0
                or rowspan != 1
                or colspan != 1
                or not header_names[column]
                or cell.find("table")
            ):
                continue
            links = cell.find_all("a", href=True)
            if len(links) != 1:
                continue
            link = links[0]
            parent = link.parent
            sole_paragraph_link = (
                isinstance(parent, Tag)
                and parent.name == "p"
                and parent.parent is cell
                and len(cell.find_all("p", recursive=False)) == 1
                and len(parent.find_all("a", href=True)) == 1
            )
            if link.parent is not cell and not sole_paragraph_link:
                continue
            label_text = " ".join(link.get_text(" ", strip=True).split())
            if cell.get_text(" ", strip=True) != label_text:
                continue
            url = normalize_url(str(link["href"]).strip(), base_url)
            owners = by_url.get(url)
            digest = next(iter(owners)) if owners and len(owners) == 1 else None
            suffix = suffixes.get(digest) if digest else Path(urlsplit(url).path).suffix
            if not suffix:
                continue
            label = _safe_link_name(link, suffix)
            label_stem = Path(label).stem.casefold() if label else ""
            header_stem = header_names[column].casefold()
            if not label or not (
                label_stem == header_stem
                if row_kind == "版本"
                else label_stem.startswith(header_stem)
            ):
                continue
            rows_by_label[(column, label_stem)].add(row_key)
            source_stem = Path(unquote(urlsplit(url).path.rsplit("/", 1)[-1])).stem
            coded = source_stem.isdecimal() or re.fullmatch(
                r"(?:[a-fA-F0-9]{12,}|(?=[A-Za-z0-9_-]{8,}$)(?=.*\d)[A-Za-z0-9_-]+)",
                source_stem,
            )
            if digest and digest in suffixes:
                if coded:
                    candidates.append((link, row_key, label, column))

    return {
        id(link): f"{row_key} - {label}"
        for link, row_key, label, column in candidates
        if row_key_counts[row_key] == 1
        and len(rows_by_label[(column, Path(label).stem.casefold())]) > 1
    }


def attachment_titles(
    article: ArticleDocument, objects: list[LocalObjectManifest], aliases: dict[str, str]
) -> dict[str, str]:
    """Return unambiguous publisher labels for generated filenames in this snapshot."""
    appendices = article.raw_metadata.get(VSB_APPENDIX_TITLES)
    if not isinstance(appendices, dict):
        appendices = {}
    if not appendices and not re.search(r"<a\b", article.body_html, re.I):
        return {}
    by_url: dict[str, set[str]] = defaultdict(set)
    appendix_urls: set[str] = set()
    suffixes = {}
    fckeditor_assets: set[str] = set()
    base = article.source_page_url or article.url
    for obj in objects:
        if obj.kind == "asset" and obj.source_url and "@" not in obj.source_url:
            by_url[normalize_url(obj.source_url)].add(obj.sha256)
            if appendices and (url := vsb_appendix_url(obj.source_url, base)):
                appendix_urls.add(url)
            if obj.filename and Path(obj.filename).stem == obj.sha256:
                suffix = Path(obj.filename).suffix
                suffixes[obj.sha256] = suffix
                if _FCK_FILE_TYPES.get(obj.content_type) == suffix.lower():
                    fckeditor_assets.add(obj.sha256)
    if not suffixes:
        return {}
    for url, digest in aliases.items():
        if "@" not in url:
            by_url[normalize_url(url)].add(digest)
            if appendices and (target := vsb_appendix_url(url, base)):
                appendix_urls.add(target)

    # Competing file titles or descriptive labels on another link to these
    # same bytes take precedence over the editor's fallback.
    choices: dict[str, set[str | None]] = defaultdict(set)
    captions: dict[str, set[str | None]] = defaultdict(set)
    fckeditor_names: dict[str, set[str | None]] = defaultdict(set)
    contextual_digests: set[str] = set()
    version_names_by_table: dict[int, dict[int, str]] = {}
    soup = BeautifulSoup(article.body_html, "html.parser")
    anchors = soup.select("a[href]")
    form_names = _smile_form_names(article, soup, by_url, suffixes)
    for link in anchors:
        href = str(link["href"]).strip()
        if not href or href.startswith("#") or "@" in href:
            continue
        url = normalize_url(href, base)
        owners = by_url.get(url)
        if not url or not owners or len(owners) != 1:
            continue
        digest = next(iter(owners))
        suffix = suffixes.get(digest)
        if suffix is None:
            continue
        if (
            digest in fckeditor_assets
            and link.has_attr("_fcksavedurl")
            and not link.get_text(strip=True)
        ):
            fckeditor_names[digest].add(_fckeditor_filename(link, suffix))
        if (
            link.get("title")
            or link.has_attr("sudyfile-attr")
            or link.get_text(strip=True).startswith("/userfiles/files/")
        ):
            name = _filename(link, article.title, suffix)
        else:
            versioned = None
            if table := link.find_parent("table"):
                table_id = id(table)
                if table_id not in version_names_by_table:
                    version_names_by_table[table_id] = _table_context_names(
                        table, base, by_url, suffixes
                    )
                versioned = version_names_by_table[table_id].get(id(link))
            name = versioned or form_names.get(id(link)) or _contextual_filename(link, suffix)
            if name:
                contextual_digests.add(digest)
            elif not (label := link.get_text(strip=True)) or _GENERIC.fullmatch(label):
                continue
        choices[digest].add(name)
        if not name and not appendices:
            captions[digest].add(_exact_caption_filename(link, url, suffix))

    for url, labels in appendices.items():
        if url not in appendix_urls or not isinstance(labels, list) or len(by_url[url]) != 1:
            continue
        digest = next(iter(by_url[url]))
        if digest not in suffixes:
            continue
        for label in labels:
            title = vsb_appendix_title(url, label) if isinstance(label, str) else None
            choices[digest].add(
                title if title and Path(title).suffix.lower() == suffixes[digest].lower() else None
            )
    resolved = {
        digest: name
        for digest, names in choices.items()
        if len(names) == 1 and (name := next(iter(names)))
    }
    digests_by_name: dict[str, set[str]] = defaultdict(set)
    for digest, name in resolved.items():
        digests_by_name[name.casefold()].add(digest)
    duplicate_contexts = set()
    for digests in digests_by_name.values():
        contextual = digests & contextual_digests
        if len(digests) > 1 and contextual:
            duplicate_contexts.update(contextual)
    resolved = {
        digest: name for digest, name in resolved.items() if digest not in duplicate_contexts
    }

    # A body caption is a fallback only. Keep existing title decisions and
    # require agreement on every descriptive link to these bytes.
    reserved = {name.casefold() for name in resolved.values()} | {
        obj.filename.casefold()
        for obj in objects
        if obj.kind == "asset" and obj.filename and obj.sha256 not in suffixes
    }
    final_captions = {
        digest: name
        for digest, names in captions.items()
        if choices[digest] == {None} and len(names) == 1 and (name := next(iter(names)))
    }
    final_captions.update(
        (digest, name)
        for digest, names in fckeditor_names.items()
        if not choices[digest] and len(names) == 1 and (name := next(iter(names)))
    )
    if not aliases and (
        qualified := _graduate_archive_filename(article, base, objects, anchors, final_captions)
    ):
        digest, filename = qualified
        final_captions[digest] = filename
    caption_counts = Counter(name.casefold() for name in final_captions.values())
    resolved.update(
        (digest, name)
        for digest, name in final_captions.items()
        if name.casefold() not in reserved and caption_counts[name.casefold()] == 1
    )
    resolved.update(selection_report_titles(article, objects, anchors, by_url, resolved))
    return resolved


def vsb_appendix_sort_orders(
    article: ArticleDocument,
    objects: list[LocalObjectManifest],
    aliases: dict[str, str],
    names: dict[str, str],
) -> dict[str, int]:
    """Map a complete VSB appendix to its archived files in source order."""
    urls = article.raw_metadata.get(VSB_APPENDIX_ORDER)
    if aliases or not isinstance(urls, list) or len(urls) < 2:
        return {}
    titles = article.raw_metadata.get(VSB_APPENDIX_TITLES)
    assets = [item for item in objects if item.kind == "asset"]
    if len(assets) != len(urls) or len(names) != len(assets):
        return {}
    if any(not isinstance(url, str) for url in urls):
        return {}
    if not isinstance(titles, dict) or len(set(urls)) != len(urls) or set(urls) != titles.keys():
        return {}
    if len({Path(name).stem.strip().casefold() for name in names.values()}) != len(assets):
        return {}

    base = article.source_page_url or article.url
    digests = {}
    for item in assets:
        if item.sort_order is not None or not item.source_url:
            return {}
        url = vsb_appendix_url(item.source_url, base)
        title = names.get(item.sha256)
        if url in digests or title is None or titles.get(url) != [title]:
            return {}
        digests[url] = item.sha256

    return {digests[url]: index for index, url in enumerate(urls)}
