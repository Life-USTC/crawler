import hashlib

import pytest
from bs4 import BeautifulSoup

from ustc_crawler.models import ArticleDocument
from ustc_crawler.sync.outbox import spool_publication

ORIGIN = "https://science.example.test"
UPLOAD = "/_upload/article/files/ab/cd/0123456789012345678901234567/"
PDF = UPLOAD + "W020141009091234567890.pdf"
SECOND_PDF = UPLOAD + "W020141009091234567891.pdf"
WORD = UPLOAD + "W020141009091234567892.doc"
PDF_MIME = "application/pdf"
WORD_MIME = "application/msword"


def _broken(href, saved, label, target="_blank", oldsrc=None):
    return (
        f'<p><a href="{href}" target="{target}" _fcksavedurl="{saved}" '
        f'oldsrc="{oldsrc or href}"{label}</a></p>'
    )


def _assets(tmp_path, specs):
    assets = {}
    for url, suffix, mime, body in specs:
        path = tmp_path / (hashlib.sha256(body).hexdigest() + suffix)
        path.write_bytes(body)
        assets[ORIGIN + url if url.startswith("/") else url] = (path, mime)
    return assets


def _names(tmp_path, html, assets):
    # The stored article is reserialized, which can reorder malformed attributes.
    archived = BeautifulSoup(html, "html.parser").decode()
    url = ORIGIN + "/2014/0922/c302a7433/page.htm"
    article = ArticleDocument(
        url, "science", "学术报告", "", "", "", "", "", archived, "", "", "wcm", url
    )
    publication, _ = spool_publication(article, tmp_path, asset_paths=assets)
    return {obj.source_url: obj.filename for obj in publication.objects if obj.kind == "asset"}


def test_empty_multitoken_fckeditor_captions_recover_original_order_and_case(tmp_path):
    html = _broken(PDF, r"C:\fakepath\alex  Poster 2014-9-22.pdf", "alex&nbsp; Poster 2014-9-22")
    html += _broken(SECOND_PDF, r"C:\fakepath\lin Poster 2014-9-22.pdf", "lin Poster 2014-9-22")
    assets = _assets(
        tmp_path,
        [(PDF, ".pdf", PDF_MIME, b"%PDF-first"), (SECOND_PDF, ".pdf", PDF_MIME, b"%PDF-second")],
    )

    assert _names(tmp_path, html, assets) == {
        ORIGIN + PDF: "alex  Poster 2014-9-22.pdf",
        ORIGIN + SECOND_PDF: "lin Poster 2014-9-22.pdf",
    }


@pytest.mark.parametrize("target", ["_blank", "学术会议日程安排"])
def test_single_authored_caption_beats_conflicting_local_basename(tmp_path, target):
    html = _broken(WORD, r"C:\Users\example\Desktop\旧通知.doc", "学术会议日程安排", target)
    assets = _assets(tmp_path, [(WORD, ".doc", WORD_MIME, b"verified office document")])

    assert _names(tmp_path, html, assets) == {ORIGIN + WORD: "学术会议日程安排.doc"}


@pytest.mark.parametrize(
    ("html", "url", "mime"),
    [
        (_broken(PDF, r"C:\fakepath\poster document.doc", "poster document"), PDF, PDF_MIME),
        (_broken(PDF, r"C:\fakepath\poster document.pdf", "speaker document"), PDF, PDF_MIME),
        (_broken(PDF, r"C:\fakepath\poster document.pdf", "document poster"), PDF, PDF_MIME),
        (_broken(PDF, r"C:\fakepath\通知.pdf", "会议日程.doc"), PDF, PDF_MIME),
        (_broken(PDF, r"C:\fakepath\通知.pdf", "会议日程", oldsrc=SECOND_PDF), PDF, PDF_MIME),
        (_broken(PDF, r"C:\fakepath\通知.pdf", "会议日程", target="另一标题"), PDF, PDF_MIME),
        (_broken(ORIGIN + PDF, r"C:\fakepath\通知.pdf", "会议日程"), PDF, PDF_MIME),
        (
            _broken("https://other.example.test" + PDF, r"C:\fakepath\通知.pdf", "会议日程"),
            "https://other.example.test" + PDF,
            PDF_MIME,
        ),
        (_broken(PDF, "https://other.example.test/通知.pdf", "会议日程"), PDF, PDF_MIME),
        (_broken(PDF, r"C:\fakepath\通知.pdf", "会议日程"), PDF, "application/octet-stream"),
        ("<pre>" + _broken(PDF, r"C:\fakepath\通知.pdf", "会议日程") + "</pre>", PDF, PDF_MIME),
        (
            "<div hidden>" + _broken(PDF, r"C:\fakepath\通知.pdf", "会议日程") + "</div>",
            PDF,
            PDF_MIME,
        ),
        (
            _broken(PDF, r"C:\fakepath\通知.pdf", "会议日程")
            + _broken(PDF, r"C:\fakepath\通知.pdf", "另一标题"),
            PDF,
            PDF_MIME,
        ),
    ],
)
def test_unsupported_envelopes_leave_the_archive_filename(tmp_path, html, url, mime):
    assets = _assets(tmp_path, [(url, ".pdf", mime, b"%PDF-body")])

    assert _names(tmp_path, html, assets) == {key: path.name for key, (path, _) in assets.items()}


def test_visible_caption_retains_priority_over_the_malformed_anchor(tmp_path):
    body = _broken(PDF, r"C:\fakepath\通知.pdf", "会议日程")
    body += f'<p><a href="{PDF}">正式报告日程.pdf</a></p>'
    assets = _assets(tmp_path, [(PDF, ".pdf", PDF_MIME, b"%PDF-body")])

    assert _names(tmp_path, body, assets) == {ORIGIN + PDF: "正式报告日程.pdf"}


def test_readable_existing_archive_filename_is_preserved(tmp_path):
    body = _broken(PDF, r"C:\fakepath\通知.pdf", "会议日程")
    path = tmp_path / "官方报告.pdf"
    path.write_bytes(b"%PDF-body")

    assert _names(tmp_path, body, {ORIGIN + PDF: (path, PDF_MIME)}) == {ORIGIN + PDF: path.name}
