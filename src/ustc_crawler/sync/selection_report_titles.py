"""Label archived employment-site reports from their literal worksheet headings."""

import hashlib
import os
import posixpath
import re
from collections import Counter
from datetime import datetime
from io import BytesIO
from pathlib import PurePosixPath
from stat import S_IFDIR, S_IFMT, S_IFREG, S_ISREG
from urllib.parse import urljoin
from xml.etree.ElementTree import Element, ParseError
from zipfile import ZIP_DEFLATED, ZIP_STORED, BadZipFile, ZipFile
from zlib import error as ZlibError

from bs4 import Tag
from defusedxml.common import DefusedXmlException
from defusedxml.ElementTree import fromstring

from ..adapters.base import is_hidden
from ..models import ArticleDocument
from .models import LocalObjectManifest

_NOTICE = re.compile(r"https://www\.job\.ustc\.edu\.cn/SelectedTrainee/info\.aspx\?itemid=[0-9]+")
_UPLOAD = re.compile(
    r"https://www\.job\.ustc\.edu\.cn/uploadfiles/[0-9]{4}/[0-9]{1,2}/[A-Za-z0-9_-]{1,80}\.xlsx"
)
_HEADER = "T类职位报名和资格审查情况"
_CUTOFF = re.compile(r"截至([0-9]{4})年([0-9]{1,2})月([0-9]{1,2})日([0-9]{1,2})点")
_RANGE = re.compile(r"([A-Z]{1,3})([1-9][0-9]{0,6})(?::([A-Z]{1,3})([1-9][0-9]{0,6}))?")
_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
_MAX_FILE = 128 * 1024
_MAX_EXPANDED = 512 * 1024
_MAIN = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_TYPES = "{http://schemas.openxmlformats.org/package/2006/content-types}"
_PACKAGE = "http://schemas.openxmlformats.org/package/2006/relationships"
_OFFICE = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_SHEET = "xl/worksheets/sheet1.xml"
_SHARED = "xl/sharedStrings.xml"
_WORKBOOK = "xl/workbook.xml"
_RELATIONSHIPS = {
    "_rels/.rels": {
        (_OFFICE + "/officeDocument", _WORKBOOK),
        (_PACKAGE + "/metadata/core-properties", "docProps/core.xml"),
        (_OFFICE + "/extended-properties", "docProps/app.xml"),
        (_OFFICE + "/custom-properties", "docProps/custom.xml"),
    },
    "xl/_rels/workbook.xml.rels": {
        (_OFFICE + "/worksheet", "worksheets/sheet1.xml"),
        (_OFFICE + "/sharedStrings", "sharedStrings.xml"),
        (_OFFICE + "/styles", "styles.xml"),
        (_OFFICE + "/theme", "theme/theme1.xml"),
        (_OFFICE + "/calcChain", "calcChain.xml"),
    },
    "xl/worksheets/_rels/sheet1.xml.rels": {
        (_OFFICE + "/printerSettings", "../printerSettings/printerSettings1.bin"),
    },
}
_REQUIRED = {
    "[Content_Types].xml",
    "_rels/.rels",
    "xl/_rels/workbook.xml.rels",
    _WORKBOOK,
    _SHEET,
    _SHARED,
}
_PARTS = (
    _REQUIRED
    | _RELATIONSHIPS.keys()
    | {
        "docProps/app.xml",
        "docProps/core.xml",
        "docProps/custom.xml",
        "xl/calcChain.xml",
        "xl/printerSettings/printerSettings1.bin",
        "xl/styles.xml",
        "xl/theme/theme1.xml",
    }
)
_DIRECTORIES = {
    parent.as_posix() + "/"
    for part in _PARTS
    for parent in PurePosixPath(part).parents
    if parent != PurePosixPath(".")
}


def _xml(book: ZipFile, name: str) -> Element:
    data = book.read(name)
    try:
        return fromstring(data, forbid_dtd=True, forbid_entities=True, forbid_external=True)
    except LookupError as error:
        raise ValueError("unsupported workbook XML encoding") from error


def _header_rows_covered(ref: str) -> set[int]:
    match = _RANGE.fullmatch(ref)
    if not match:
        raise ValueError("invalid worksheet region")
    column, first, end_column, last = match.groups()
    top, bottom = int(first), int(last or first)
    if top > bottom or (end_column and (len(column), column) > (len(end_column), end_column)):
        raise ValueError("reversed worksheet region")
    return {row for row in (1, 2) if column == "A" and top <= row <= bottom}


def _header_cells(sheet: Element) -> tuple[Element, Element] | None:
    if sheet.tag != _MAIN + "worksheet" or not (
        len(data := sheet.findall(_MAIN + "sheetData")) == 1
    ):
        return None
    if any(
        node.get("zeroHeight", "0") not in {"0", "false"}
        or not 0 < float(node.get("defaultRowHeight", "1")) < 500
        for node in sheet.findall(_MAIN + "sheetFormatPr")
    ):
        return None
    for column in sheet.iter(_MAIN + "col"):
        if int(column.get("min", "")) == 1 and (
            column.get("hidden", "0") not in {"0", "false"}
            or not 0 < float(column.get("width", "1")) <= 255
        ):
            return None
    merged_headers: set[int] = set()
    for merge in sheet.iter(_MAIN + "mergeCell"):
        ref = merge.get("ref", "")
        for row in _header_rows_covered(ref):
            # Formatting may extend a headline across columns, anchored in A.
            if row in merged_headers or not re.fullmatch(rf"A{row}:[A-Z]{{1,3}}{row}", ref):
                return None
            merged_headers.add(row)
    for formula in sheet.iter(_MAIN + "f"):
        if "ref" in formula.attrib and _header_rows_covered(formula.attrib["ref"]):
            return None
    rows = [row for row in data[0].findall(_MAIN + "row") if row.get("r") in {"1", "2"}]
    if [row.get("r") for row in rows] != ["1", "2"]:
        return None
    result = []
    for i, row in enumerate(rows, start=1):
        if row.get("hidden", "0") not in {"0", "false"} or not 0 < float(row.get("ht", "1")) < 500:
            return None
        matches = [cell for cell in sheet.iter(_MAIN + "c") if cell.get("r") == f"A{i}"]
        if len(matches) != 1 or matches[0] not in row:
            return None
        result.append(matches[0])
    return result[0], result[1]


def _validated_xlsx_cutoff(data: bytes) -> datetime | None:
    if not data.startswith(b"PK\x03\x04"):
        return None
    with ZipFile(BytesIO(data)) as book:
        entries = book.infolist()
        names = set(book.namelist())
        if (
            len(entries) > 24
            or len(entries) != len(names)
            or not _REQUIRED <= names <= _PARTS | _DIRECTORIES
            or sum(info.file_size for info in entries) > _MAX_EXPANDED
            or any(
                info.filename != info.orig_filename
                or info.flag_bits & ~0x80E
                or info.compress_type not in {ZIP_STORED, ZIP_DEFLATED}
                or S_IFMT(info.external_attr >> 16)
                not in {0, S_IFDIR if info.is_dir() else S_IFREG}
                for info in entries
            )
            or book.testzip()
        ):
            return None

        relations: dict[str, dict[str, tuple[str, str]]] = {}
        for part, allowed in _RELATIONSHIPS.items():
            if part not in names:
                continue
            root = _xml(book, part)
            if root.tag != "{" + _PACKAGE + "}Relationships" or root.attrib:
                return None
            ids: dict[str, tuple[str, str]] = {}
            directory = PurePosixPath(part).parent.parent.as_posix()
            for node in root:
                key = node.get("Id", "")
                pair = node.get("Type", ""), node.get("Target", "")
                if (
                    node.tag != "{" + _PACKAGE + "}Relationship"
                    or set(node.attrib) != {"Id", "Type", "Target"}
                    or len(node)
                    or not key
                    or key in ids
                    or pair not in allowed
                    or pair in ids.values()
                    or posixpath.normpath(posixpath.join(directory, pair[1])) not in names
                ):
                    return None
                ids[key] = pair
            relations[part] = ids
        if (_OFFICE + "/officeDocument", _WORKBOOK) not in relations["_rels/.rels"].values():
            return None
        if (_OFFICE + "/sharedStrings", "sharedStrings.xml") not in relations[
            "xl/_rels/workbook.xml.rels"
        ].values():
            return None
        types = _xml(book, "[Content_Types].xml")
        main_types = [
            node.get("ContentType")
            for node in types.findall(_TYPES + "Override")
            if node.get("PartName") == "/" + _WORKBOOK
        ]
        if types.tag != _TYPES + "Types" or main_types != [_MIME + ".main+xml"]:
            return None
        workbook = _xml(book, _WORKBOOK)
        sheets = workbook.findall(f"{_MAIN}sheets/{_MAIN}sheet")
        if (
            workbook.tag != _MAIN + "workbook"
            or len(sheets) != 1
            or workbook.find(_MAIN + "externalReferences") is not None
        ):
            return None
        if sheets[0].get("state", "visible") != "visible" or relations[
            "xl/_rels/workbook.xml.rels"
        ].get(sheets[0].get("{" + _OFFICE + "}id", "")) != (
            _OFFICE + "/worksheet",
            "worksheets/sheet1.xml",
        ):
            return None
        cells = _header_cells(_xml(book, _SHEET))
        shared = _xml(book, _SHARED)
        if not cells or shared.tag != _MAIN + "sst":
            return None
        header = []
        for cell in cells:
            if (
                cell.get("t") != "s"
                or not set(cell.attrib) <= {"r", "s", "t"}
                or len(cell) != 1
                or cell[0].tag != _MAIN + "v"
                or len(cell[0])
                or not re.fullmatch(r"[0-9]{1,5}", cell[0].text or "")
            ):
                return None
            text_index = int(cell[0].text or "")
            if text_index >= len(shared):
                return None
            item = shared[text_index]
            if (
                item.tag != _MAIN + "si"
                or len(item) != 1
                or item[0].tag != _MAIN + "t"
                or len(item[0])
            ):
                return None
            header.append(item[0].text or "")
        if header[0] == _HEADER and (match := _CUTOFF.fullmatch(header[1])):
            return datetime(*map(int, match.groups()))
    return None


def _report_cutoff(manifest: LocalObjectManifest) -> datetime | None:
    # Read only the spool snapshot that supplied the manifest's own bytes.
    # A concurrent replacement, unexpected file type or changed digest cannot
    # supply naming evidence, even when the original manifest matched.
    if not 0 < manifest.size <= _MAX_FILE:
        return None
    try:
        fd = os.open(manifest.local_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as handle:
            info = os.fstat(handle.fileno())
            if not S_ISREG(info.st_mode) or info.st_size != manifest.size:
                return None
            data = handle.read(manifest.size + 1)
        if len(data) != manifest.size or hashlib.sha256(data).hexdigest() != manifest.sha256:
            return None
        return _validated_xlsx_cutoff(data)
    except (
        OSError,
        ValueError,
        RuntimeError,
        ParseError,
        DefusedXmlException,
        BadZipFile,
        EOFError,
        ZlibError,
    ):
        return None


def selection_report_titles(
    article: ArticleDocument,
    objects: list[LocalObjectManifest],
    anchors: list[Tag],
    owners: dict[str, set[str]],
    resolved: dict[str, str],
) -> dict[str, str]:
    if (
        article.source_id != "careers"
        or not _NOTICE.fullmatch(article.url)
        or (article.source_page_url and article.source_page_url != article.url)
    ):
        return {}
    references: Counter[str] = Counter()
    for anchor in anchors:
        if is_hidden(anchor) or any(is_hidden(parent) for parent in anchor.parents):
            continue
        try:
            target = urljoin(article.url, str(anchor["href"]))
        except ValueError:
            continue
        if _UPLOAD.fullmatch(target):
            references[target] += 1
    candidates = [
        obj
        for obj in objects
        if obj.kind == "asset"
        and obj.content_type == _MIME
        and obj.filename == f"{obj.sha256}.xlsx"
        and obj.sha256 not in resolved
        and obj.source_url
        and references[obj.source_url] == 1
        and owners.get(obj.source_url) == {obj.sha256}
    ]
    if not 2 <= len(candidates) <= 16:
        return {}
    cutoffs = {obj.sha256: cutoff for obj in candidates if (cutoff := _report_cutoff(obj))}
    if len(cutoffs) < 2 or len(cutoffs) != len(set(cutoffs.values())):
        return {}
    names = {
        digest: (f"{_HEADER}（截至{date.year}年{date.month}月{date.day}日{date.hour}点）.xlsx")
        for digest, date in cutoffs.items()
    }
    reserved = {name.casefold() for name in resolved.values()} | {
        obj.filename.casefold() for obj in objects if obj.kind == "asset" and obj.filename
    }
    return names if not any(name.casefold() in reserved for name in names.values()) else {}
