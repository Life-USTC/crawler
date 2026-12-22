import hashlib
from io import BytesIO
from zipfile import ZIP_DEFLATED, ZipFile

import pytest

from ustc_crawler.extract import extract_page
from ustc_crawler.sync.outbox import spool_file, spool_publication
from ustc_crawler.sync.selection_report_titles import _report_cutoff

ROOT = "https://www.job.ustc.edu.cn"
NOTICE = ROOT + "/SelectedTrainee/info.aspx?itemid=47806"
MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
OFFICE = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PACKAGE = "http://schemas.openxmlformats.org/package/2006/relationships"
SHEET = "xl/worksheets/sheet1.xml"
STRINGS = "xl/sharedStrings.xml"
RELATIONS = "xl/_rels/workbook.xml.rels"
FIRST_HEADING = "T类职位报名和资格审查情况"
FIRST_DATE = "截至2028年2月29日18点"
NEXT_DATE = "截至2028年3月1日9点"


def _xlsx(cutoff=FIRST_DATE, *, change=None, extra=None):
    contents = {
        "[Content_Types].xml": (
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            f'<Override PartName="/xl/workbook.xml" ContentType="{MIME}.main+xml"/></Types>'
        ),
        "_rels/.rels": (
            f'<Relationships xmlns="{PACKAGE}"><Relationship Id="rId1" '
            f'Type="{OFFICE}/officeDocument" Target="xl/workbook.xml"/></Relationships>'
        ),
        RELATIONS: (
            f'<Relationships xmlns="{PACKAGE}">'
            f'<Relationship Id="rId1" Type="{OFFICE}/worksheet" Target="worksheets/sheet1.xml"/>'
            f'<Relationship Id="rId2" Type="{OFFICE}/sharedStrings" Target="sharedStrings.xml"/>'
            "</Relationships>"
        ),
        "xl/workbook.xml": (
            f'<workbook xmlns="{MAIN}" xmlns:r="{OFFICE}"><sheets>'
            '<sheet name="统计" sheetId="1" r:id="rId1"/></sheets></workbook>'
        ),
        SHEET: (
            f'<worksheet xmlns="{MAIN}"><sheetFormatPr defaultRowHeight="15"/>'
            '<cols><col min="1" max="1" width="10"/></cols><sheetData>'
            '<row r="1"><c r="A1" t="s"><v>0</v></c></row>'
            '<row r="2"><c r="A2" t="s"><v>1</v></c></row>'
            '<row r="3"><c r="A3"><f>1+1</f><v>2</v></c></row></sheetData>'
            '<mergeCells><mergeCell ref="A1:G1"/><mergeCell ref="A2:G2"/></mergeCells>'
            "</worksheet>"
        ),
        STRINGS: (
            f'<sst xmlns="{MAIN}"><si><t>{FIRST_HEADING}</t></si><si><t>{cutoff}</t></si></sst>'
        ),
    }
    if change:
        part, old, new = change
        assert old in contents[part]
        contents[part] = contents[part].replace(old, new, 1)
    contents.update(extra or {})
    buf = BytesIO()
    with ZipFile(buf, "w", ZIP_DEFLATED) as package:
        for name, content in contents.items():
            package.writestr(name, content)
    return buf.getvalue()


def _assets(tmp_path, contents):
    result = {}
    for i, data in enumerate(contents):
        path = tmp_path / (hashlib.sha256(data).hexdigest() + ".xlsx")
        path.write_bytes(data)
        result[f"{ROOT}/uploadfiles/2028/02/report{i}.xlsx"] = (path, MIME)
    return result


def _spool(tmp_path, assets, *, url=NOTICE, source="careers", extra=""):
    anchors = "".join(
        f'<p><a href="{item.removeprefix(ROOT)}">{label}</a></p>'
        for item, label in zip(assets, ("", "资格审查统计", "资格审查统计"), strict=False)
    )
    html = f"<article><h1>定向选调公告</h1>{anchors}{extra}</article>"
    article = extract_page(url, html, "text/html", source).article
    article.body_html = html
    snapshot, local = spool_publication(article, tmp_path, asset_paths=assets)
    return ({m.sha256: m.filename for m in snapshot.objects if m.kind == "asset"}, local)


def test_distinct_literal_report_dates_rename_only_the_matched_downloads(tmp_path):
    assets = _assets(tmp_path, [_xlsx(), _xlsx(NEXT_DATE), b"another archived attachment"])
    filenames, local = _spool(tmp_path, assets)
    expected = {
        path.stem: filename
        for (path, _), filename in zip(
            assets.values(),
            [
                f"{FIRST_HEADING}（{FIRST_DATE}）.xlsx",
                f"{FIRST_HEADING}（{NEXT_DATE}）.xlsx",
                list(assets.values())[-1][0].name,
            ],
            strict=True,
        )
    }
    assert filenames == expected
    assert {m.sha256: m.filename for m in local if m.kind == "asset"} == expected
    assert {m.source_url for m in local if m.kind == "asset"} == set(assets)


@pytest.mark.parametrize(
    "change",
    [
        ("xl/workbook.xml", "<sheet name=", '<sheet state="hidden" name='),
        (SHEET, '<row r="2">', '<row r="2" hidden="1">'),
        (SHEET, 'max="1" width=', 'max="1" hidden="1" width='),
        (SHEET, '<c r="A2" t="s">', '<c r="A2" t="s"><f>1</f>'),
        (SHEET, "<f>1+1</f>", '<f t="array" ref="A2:A3">1+1</f>'),
        (SHEET, 'ref="A1:G1"', 'ref="A1:G2"'),
        (SHEET, '<c r="A2" t="s">', '<c r="A2" t="s"><v>1</v></c><c r="A2" t="s">'),
        (STRINGS, f"<t>{FIRST_HEADING}</t>", f"<r><t>{FIRST_HEADING}</t></r>"),
        (STRINGS, f'<sst xmlns="{MAIN}">', f'<!DOCTYPE sst><sst xmlns="{MAIN}">'),
        (STRINGS, FIRST_DATE, "截至2027年2月29日18点"),
        (STRINGS, FIRST_DATE, "截至2028年2月29日24点"),
        (RELATIONS, 'Target="worksheets/sheet1.xml"', 'TargetMode="External" Target="sheet.xlsx"'),
        (RELATIONS, 'Target="worksheets/sheet1.xml"', 'Target="worksheets/sheet2.xml"'),
        (RELATIONS, "<Relationships ", '<Relationships xml:base="https://outside.example.test/" '),
    ],
)
def test_ambiguous_or_unsafe_workbook_cannot_supply_a_name(tmp_path, change):
    assets = _assets(tmp_path, [_xlsx(change=change), _xlsx(NEXT_DATE)])
    filenames, _ = _spool(tmp_path, assets)
    assert filenames == {path.stem: path.name for path, _ in assets.values()}


def test_unsupported_xml_encoding_keeps_the_original_filenames(tmp_path):
    unknown_encoding = _xlsx(
        change=(STRINGS, "<sst ", '<?xml version="1.0" encoding="unknown-encoding"?><sst ')
    )
    assets = _assets(tmp_path, [unknown_encoding, _xlsx(NEXT_DATE)])

    filenames, _ = _spool(tmp_path, assets)

    assert filenames == {path.stem: path.name for path, _ in assets.values()}


@pytest.mark.parametrize(
    "background",
    [
        b"PK\x03\x04broken",
        _xlsx(extra={"xl/externalLinks/link.xml": ""}),
        _xlsx(extra={"xl/styles.xml": " " * (512 * 1024)}),
    ],
)
def test_corrupt_unknown_or_over_budget_zip_is_ignored(tmp_path, background):
    assets = _assets(tmp_path, [background, _xlsx(NEXT_DATE)])
    filenames, _ = _spool(tmp_path, assets)
    assert filenames == {path.stem: path.name for path, _ in assets.values()}


@pytest.mark.parametrize(
    ("url", "source", "extra"),
    [
        (NOTICE, "supplemental-job", ""),
        (NOTICE + "&mode=other", "careers", ""),
        (NOTICE, "careers", '<a href="/uploadfiles/2028/02/report0.xlsx">另一处</a>'),
    ],
)
def test_known_source_and_unambiguous_original_link_are_required(tmp_path, url, source, extra):
    assets = _assets(tmp_path, [_xlsx(), _xlsx(NEXT_DATE)])
    filenames, _ = _spool(tmp_path, assets, url=url, source=source, extra=extra)
    assert filenames == {path.stem: path.name for path, _ in assets.values()}


def test_equal_cutoff_on_different_archives_is_ambiguous(tmp_path):
    assets = _assets(
        tmp_path, [_xlsx(), _xlsx(change=(SHEET, "<f>1+1</f>", "<f>1+2</f>")), _xlsx(NEXT_DATE)]
    )
    filenames, _ = _spool(tmp_path, assets)
    assert filenames == {path.stem: path.name for path, _ in assets.values()}


def test_changed_snapshot_cannot_supply_title(tmp_path):
    data = _xlsx()
    path = tmp_path / (hashlib.sha256(data).hexdigest() + ".xlsx")
    path.write_bytes(data)
    manifest = spool_file(path, kind="asset", content_type=MIME)
    path.write_bytes(data[:-1] + bytes([data[-1] ^ 1]))
    assert _report_cutoff(manifest) is None
