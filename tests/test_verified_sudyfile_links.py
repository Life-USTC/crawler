import difflib
from pathlib import Path

from ustc_crawler.extract import _image_refs, _image_source_map, _parse_html
from ustc_crawler.markdown import html_to_markdown
from ustc_crawler.models import ArticleDocument
from ustc_crawler.sync.outbox import spool_publication

BASE = "https://careers.ustc.edu.cn/notices/1.htm"
PDF = "https://careers.ustc.edu.cn/_upload/article/files/notice.pdf"


def _article(html: str) -> ArticleDocument:
    images = _image_refs(_parse_html(html), BASE)
    return ArticleDocument(
        url=BASE,
        source_id="unit-careers",
        title="Notice",
        author="",
        published_at="2026-12-22T00:00:00+08:00",
        updated_at="",
        category="",
        summary="",
        body_html=html,
        body_text="",
        body_markdown=html_to_markdown(
            html,
            base_url=BASE,
            image_sources=_image_source_map(images),
            strict_image_sources=True,
        ),
        extraction_method="test",
        source_page_url=BASE,
        images=images,
    )


def _spool(article: ArticleDocument, tmp_path: Path, files: dict[str, Path] | None = None):
    paths = {url: (path, "application/pdf") for url, path in (files or {}).items()}
    return spool_publication(article, tmp_path, asset_paths=paths)


def _pdf(tmp_path: Path, contents: bytes) -> Path:
    import hashlib

    path = tmp_path / f"{hashlib.sha256(contents).hexdigest()}.pdf"
    path.write_bytes(contents)
    return path


def _markdown_object(objects):
    item = next(value for value in objects if value.kind == "body_markdown")
    return Path(item.local_path).read_text(encoding="utf-8")


def test_spools_one_named_link_for_duplicate_verified_empty_anchors(tmp_path: Path) -> None:
    html = (
        "<p>附件："
        f"<a href=\"{PDF}\" sudyfile-attr=\"{{'title':'指南.pdf'}}\"></a>"
        f"<a href=\"{PDF}\" sudyfile-attr=\"{{'title':'指南.pdf'}}\"></a>"
        "</p>"
    )
    article = _article(html)
    original_markdown = article.body_markdown
    data = b"%PDF-1.4\nverified attachment\n"
    asset_path = _pdf(tmp_path, data)

    publication, objects = _spool(article, tmp_path, {PDF: asset_path})

    markdown = _markdown_object(objects)
    assert markdown == f"附件：[指南.pdf]({PDF})"
    assert article.body_markdown == original_markdown
    body_html = next(obj for obj in objects if obj.kind == "body_html")
    assert Path(body_html.local_path).read_text(encoding="utf-8") == html
    [asset] = [obj for obj in objects if obj.kind == "asset"]
    assert asset.filename == "指南.pdf"
    assert Path(asset.local_path).read_bytes() == data
    assert any(obj.kind == "body_markdown" for obj in publication.objects)


def test_does_not_add_unverified_or_mismatched_titles(tmp_path: Path) -> None:
    html = f'<a href="{PDF}" sudyfile-attr="{{\'title\':\'指南.pdf\'}}" title="different.pdf"></a>'
    article = _article(html)
    data = b"%PDF-1.4\nverified attachment\n"
    asset_path = _pdf(tmp_path, data)

    _, without_asset = _spool(article, tmp_path / "without-asset")
    _, mismatch = _spool(article, tmp_path / "mismatch", {PDF: asset_path})

    assert not any(obj.kind == "body_markdown" for obj in without_asset)
    assert not any(obj.kind == "body_markdown" for obj in mismatch)


def test_rejects_same_filename_for_distinct_asset_digests(tmp_path: Path) -> None:
    second = "https://careers.ustc.edu.cn/_upload/article/files/other.pdf"
    html = (
        f"<a href=\"{PDF}\" sudyfile-attr=\"{{'title':'指南.pdf'}}\"></a>"
        f"<a href=\"{second}\" sudyfile-attr=\"{{'title':'指南.pdf'}}\"></a>"
    )
    article = _article(html)
    files = {
        PDF: _pdf(tmp_path, b"%PDF-1.4\nfirst file\n"),
        second: _pdf(tmp_path, b"%PDF-1.4\nsecond file\n"),
    }

    _, objects = _spool(article, tmp_path / "conflict", files)

    assert not any(obj.kind == "body_markdown" for obj in objects)


def test_keeps_image_markdown_byte_for_byte_when_adding_verified_link(tmp_path: Path) -> None:
    html = (
        '<p><img src="/images/poster.jpg" alt="poster"></p>'
        f"<p><a href=\"{PDF}\" sudyfile-attr=\"{{'title':'指南.pdf'}}\"></a></p>"
    )
    article = _article(html)
    original = article.body_markdown
    data = b"%PDF-1.4\nverified attachment\n"
    asset_path = _pdf(tmp_path, data)

    _, objects = _spool(article, tmp_path, {PDF: asset_path})

    rendered = _markdown_object(objects)
    operations = [
        operation
        for operation, _, _, _, _ in difflib.SequenceMatcher(
            a=original, b=rendered, autojunk=False
        ).get_opcodes()
    ]
    assert operations.count("insert") == 1
    assert all(operation in {"equal", "insert"} for operation in operations)
    assert original.count("![poster]") == rendered.count("![poster]") == 1


def test_direct_markdown_conversion_needs_verified_mapping() -> None:
    html = f"<a href=\"{PDF}\" sudyfile-attr=\"{{'title':'指南.pdf'}}\"></a>"

    assert html_to_markdown(html, base_url=BASE) == ""
    assert (
        html_to_markdown(
            html,
            base_url=BASE,
            verified_attachment_titles={PDF: "指南.pdf"},
        )
        == f"[指南.pdf]({PDF})"
    )


def test_skips_hidden_unsafe_and_image_anchors() -> None:
    hidden = f"<a hidden href=\"{PDF}\" sudyfile-attr=\"{{'title':'指南.pdf'}}\"></a>"
    unsafe = (
        "<a href=\"https://outside.example/guide.pdf\" sudyfile-attr=\"{'title':'指南.pdf'}\"></a>"
    )
    image = f'<a href="{PDF}" sudyfile-attr="{{\'title\':\'指南.pdf\'}}"><img src="/icon.pdf"></a>'
    html = hidden + unsafe + image

    rendered = html_to_markdown(
        html,
        base_url=BASE,
        verified_attachment_titles={PDF: "指南.pdf"},
    )
    assert rendered == f"[![](https://careers.ustc.edu.cn/icon.pdf)]({PDF})"
    assert "指南.pdf" not in rendered


def test_skips_already_visible_and_competing_links() -> None:
    same_target = (
        f"<p><a href=\"{PDF}\" sudyfile-attr=\"{{'title':'指南.pdf'}}\"></a>"
        f'<a href="{PDF}">已有链接</a></p>'
    )
    competing = (
        f"<p><a href=\"{PDF}\" sudyfile-attr=\"{{'title':'指南.pdf'}}\"></a>"
        '<a href="https://careers.ustc.edu.cn/_upload/article/files/other.pdf">'
        "另一个文件</a></p>"
    )
    mapping = {PDF: "指南.pdf"}

    assert html_to_markdown(same_target, base_url=BASE, verified_attachment_titles=mapping) == (
        f"[已有链接]({PDF})"
    )
    assert html_to_markdown(competing, base_url=BASE, verified_attachment_titles=mapping) == (
        "[另一个文件](https://careers.ustc.edu.cn/_upload/article/files/other.pdf)"
    )
