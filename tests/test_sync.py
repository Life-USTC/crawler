import hashlib
import json
import sys
import unicodedata
import unittest
from contextlib import closing
from dataclasses import replace
from datetime import datetime
from html import escape
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlencode
from zipfile import ZipFile

from bs4 import NavigableString
from markdown_it import MarkdownIt
from pydantic import ValidationError
from sqlalchemy import event, func, select, text

from ustc_crawler.canonicalize import MAX_ARCHIVED_VIDEO_BYTES
from ustc_crawler.db import ALEMBIC_HEAD
from ustc_crawler.db.models import Article, SyncBatch, SyncBatchItem, SyncOutbox, SyncRun
from ustc_crawler.extract import extract_page
from ustc_crawler.markdown import html_to_markdown, image_source_hash, local_image_url
from ustc_crawler.models import ArticleDocument, ImageRef, SourceConfig, sanitize_text
from ustc_crawler.store import Store, article_bundle_path
from ustc_crawler.sync.models import (
    MAX_INLINE_OBJECT_SIZE,
    MAX_OBJECT_SIZE,
    IngestionBatch,
    IngestionPublication,
    ObjectManifest,
    PublicationObjectPlanRequest,
    PublicationObjectUploadResponse,
    PublicationSourceDescriptor,
    TombstonePublication,
    build_ingestion_batch,
    build_publication,
    normalize_publication_timestamp,
    revision_hash_for_article,
)
from ustc_crawler.sync.outbox import (
    IngestionOutbox,
    spool_article_objects,
    spool_file,
    spool_publication,
    wire_manifest,
)

FIXTURE = Path(__file__).parent / "fixtures" / "ingestion_batch.json"


class IngestionProtocolTests(unittest.TestCase):
    def test_large_asset_limit_does_not_expand_text_objects(self) -> None:
        digest = hashlib.sha256(b"x").hexdigest()
        self.assertEqual(
            ObjectManifest(
                kind="asset", sha256=digest, size=MAX_OBJECT_SIZE, contentType="video/mp4"
            ).size,
            MAX_OBJECT_SIZE,
        )
        with self.assertRaises(ValidationError):
            ObjectManifest(
                kind="body_html",
                sha256=digest,
                size=MAX_INLINE_OBJECT_SIZE + 1,
                contentType="text/html",
            )
        with self.assertRaises(ValidationError):
            ObjectManifest(
                kind="asset",
                sha256=digest,
                size=MAX_OBJECT_SIZE + 1,
                contentType="video/mp4",
            )

    def test_partial_upload_response_is_strict_and_requires_a_byte_offset(self) -> None:
        value = {
            "batchId": "batch",
            "kind": "asset",
            "sha256": hashlib.sha256(b"x").hexdigest(),
            "status": "partial",
            "nextOffset": 16 * 1024 * 1024,
        }
        self.assertEqual(
            PublicationObjectUploadResponse.model_validate(value).next_offset, value["nextOffset"]
        )
        with self.assertRaises(ValidationError):
            PublicationObjectUploadResponse.model_validate({**value, "extra": True})
        with self.assertRaises(ValidationError):
            PublicationObjectUploadResponse.model_validate(
                {key: val for key, val in value.items() if key != "nextOffset"}
            )
        for invalid in (
            {"kind": "body_html"},
            {"nextOffset": 1},
            {"nextOffset": 2**31},
            {"nextOffset": 16 * 1024 * 1024 + 1},
            {"status": "linked"},
            {"status": "linked", "nextOffset": None},
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValidationError):
                PublicationObjectUploadResponse.model_validate({**value, **invalid})

    @staticmethod
    def _classifier_article(
        url: str,
        title: str,
        *,
        publication_type: str = "",
        classifier_version: str = "",
    ) -> ArticleDocument:
        return ArticleDocument(
            url=url,
            source_id="source",
            title=title,
            author="",
            published_at="2026-08-20",
            updated_at="",
            category="",
            summary="",
            body_html="<p>Body</p>",
            body_text="Body",
            body_markdown="Body",
            extraction_method="html",
            source_page_url=url,
            publication_type=publication_type,
            classifier_version=classifier_version,
        )

    def test_wire_fixture_matches_strict_camel_case_contract(self) -> None:
        payload = json.loads(FIXTURE.read_text(encoding="utf-8"))
        batch = IngestionBatch.model_validate(payload)
        expected_wire = json.loads(json.dumps(payload))
        for item in expected_wire["items"]:
            for key in [key for key, value in item.items() if value is None]:
                item.pop(key)
        self.assertEqual(batch.payload_dict(), expected_wire)
        self.assertEqual(IngestionBatch.model_validate(batch.payload_dict()), batch)
        self.assertEqual(
            set(payload),
            {
                "protocolVersion",
                "producerVersion",
                "clientRunId",
                "batchId",
                "observedAt",
                "sources",
                "items",
            },
        )
        self.assertNotIn("local_path", batch.payload_bytes().decode())
        with self.assertRaises(ValidationError):
            IngestionBatch.model_validate(payload | {"article_id": "legacy"})
        with self.assertRaises(ValidationError):
            IngestionBatch.model_validate(
                payload
                | {
                    "items": [
                        payload["items"][0] | {"article_id": "legacy"},
                    ]
                }
            )
        plan = PublicationObjectPlanRequest(
            batchId="batch-0001",
            objects=[{"kind": "body_html", "sha256": "b" * 64}],
        )
        self.assertEqual(
            plan.model_dump(by_alias=True),
            {"batchId": "batch-0001", "objects": [{"kind": "body_html", "sha256": "b" * 64}]},
        )
        with self.assertRaises(ValidationError):
            PublicationObjectPlanRequest(
                batchId="batch-0001",
                objects=[{"kind": "body_html", "sha256": "b" * 64}] * 101,
            )

    def test_unchanged_legacy_classifier_version_keeps_the_revision_hash(self) -> None:
        article = self._classifier_article(
            "https://example.edu/news/legacy",
            "A saved news item",
            publication_type="news",
            classifier_version="publication-v3",
        )

        legacy_hash = revision_hash_for_article(
            article,
            publication_type="news",
            classifier_version="publication-v3",
        )
        publication = build_publication(article)

        self.assertEqual(publication.publication_type, "news")
        self.assertEqual(publication.classifier_version, "publication-v3")
        self.assertEqual(publication.revision_hash, legacy_hash)
        self.assertEqual(revision_hash_for_article(article), legacy_hash)

    def test_changed_legacy_classifier_type_uses_v4_and_is_reclassified(self) -> None:
        article = self._classifier_article(
            "https://example.edu/news/notice-prefix",
            "【通知】职工体检安排",
            publication_type="news",
            classifier_version="publication-v3",
        )

        publication = build_publication(article)

        self.assertEqual(publication.publication_type, "notice")
        self.assertEqual(publication.classifier_version, "publication-v4")
        self.assertEqual(
            publication.revision_hash,
            revision_hash_for_article(article, publication_type="notice"),
        )

    def test_explicit_type_and_classifier_version_override_legacy_defaults(self) -> None:
        article = self._classifier_article(
            "https://example.edu/news/explicit-override",
            "【通知】职工体检安排",
            publication_type="news",
            classifier_version="publication-v3",
        )

        publication = build_publication(
            article,
            publication_type="news",
            classifier_version="wechat-v1",
        )

        self.assertEqual(publication.publication_type, "news")
        self.assertEqual(publication.classifier_version, "wechat-v1")
        self.assertEqual(
            publication.revision_hash,
            revision_hash_for_article(
                article,
                publication_type="news",
                classifier_version="wechat-v1",
            ),
        )

    def test_site_label_and_absent_summary_share_a_revision(self) -> None:
        url = "https://www.teach.ustc.edu.cn/notice/notice-info/1.html"
        html = """
        <html><head>{meta}</head><body>
        <h1>关于课程安排的通知</h1>
        <article><p>请同学们留意最新课程安排，并按时到指定教室上课。</p></article>
        </body></html>
        """

        def revision(meta: str) -> IngestionPublication:
            page = extract_page(url, html.format(meta=meta), source_id="teaching")
            assert page.article is not None
            return build_publication(page.article)

        label = '<meta name="description" content="中国科学技术大学教务处主页">'
        without = revision("")
        branded = revision(label)
        self.assertEqual(without.classifier_version, "publication-v4")
        self.assertIsNone(branded.summary)
        self.assertEqual(branded.revision_hash, without.revision_hash)
        corrected = revision(label + '<meta name="description" content="周三下午调课">')
        self.assertEqual(corrected.summary, "周三下午调课")
        self.assertNotEqual(corrected.revision_hash, without.revision_hash)

    def test_featured_teaching_story_keeps_its_leaf_category_and_news_type(self) -> None:
        html = """
        <html><head><meta property="article:published_time" content="2026-09-01"></head>
        <body><div class="breadcrumbs">
          <a class="taxonomy category" href="/category/notice">通知新闻</a>
          <a class="taxonomy category" href="/category/notice/notice-info">信息</a>
          <span>教学成果展在校内举办</span>
        </div>
        <article><h1>教学成果展在校内举办</h1><p>师生们在活动中心交流课程项目和学习心得。</p></article>
        </body></html>
        """
        page = extract_page(
            "https://www.teach.ustc.edu.cn/featured/1.html", html, source_id="teaching"
        )
        assert page.article is not None
        item = build_publication(page.article)
        self.assertEqual(item.category, "信息")
        self.assertEqual(item.publication_type, "news")

    def test_missing_only_is_explicit_and_live_payload_is_unchanged(self) -> None:
        payload = json.loads(FIXTURE.read_text(encoding="utf-8"))
        repair = IngestionBatch.model_validate(payload | {"revisionPolicy": "missingOnly"})
        self.assertEqual(repair.payload_dict()["revisionPolicy"], "missingOnly")
        self.assertNotIn("revisionPolicy", IngestionBatch.model_validate(payload).payload_dict())

    def test_dates_are_normalized_from_both_legacy_forms(self) -> None:
        self.assertEqual(
            normalize_publication_timestamp("2026-08-20"),
            "2026-08-20T00:00:00+08:00",
        )
        self.assertEqual(
            normalize_publication_timestamp("2026-08-20T09:30:00"),
            "2026-08-20T09:30:00+08:00",
        )
        self.assertEqual(
            normalize_publication_timestamp("2026-08-20T01:30:00Z"),
            "2026-08-20T09:30:00+08:00",
        )

    def test_tombstone_branch_has_no_publication_fields(self) -> None:
        source = PublicationSourceDescriptor(
            id="source",
            name="Source",
            organizationLevel="department",
            allowedHosts=["example.edu"],
            seedUrls=["https://example.edu/"],
        )
        item = {
            "sourceId": "source",
            "canonicalUrl": "https://example.edu/a",
            "revisionHash": "a" * 64,
            "observedAt": "2026-08-20",
            "tombstone": True,
        }
        batch = build_ingestion_batch(
            [
                IngestionBatch.model_validate(
                    {
                        "protocolVersion": "1",
                        "producerVersion": "test",
                        "clientRunId": "run",
                        "batchId": "batch",
                        "observedAt": "2026-08-20",
                        "sources": [source.model_dump(by_alias=True)],
                        "items": [item],
                    }
                ).items[0]
            ],
            sources=[source],
            client_run_id="run",
            batch_id="batch",
            observed_at="2026-08-20",
            producer_version="test",
        )
        self.assertEqual(
            batch.payload_dict()["items"], [item | {"observedAt": "2026-08-20T00:00:00+08:00"}]
        )

    def test_publication_builder_bounds_malformed_parser_fields(self) -> None:
        article = ArticleDocument(
            url="https://example.edu/news/oversized",
            source_id="source",
            title="T" * 1_001,
            author="A" * 501,
            published_at="",
            updated_at="",
            category="C" * 501,
            summary="S" * 20_001,
            body_html="",
            body_text="B" * 5_000_001,
            body_markdown="",
            extraction_method="E" * 201,
            source_page_url="https://example.edu/news/oversized",
        )
        objects = [
            ObjectManifest(
                kind="asset",
                sha256=f"{index:064x}",
                size=1,
                contentType="application/octet-stream",
            )
            for index in range(200)
        ]

        publication = build_publication(article, objects=objects)

        self.assertEqual(len(publication.title), 1_000)
        self.assertEqual(len(publication.author or ""), 500)
        self.assertEqual(len(publication.category or ""), 500)
        self.assertEqual(len(publication.summary or ""), 20_000)
        self.assertEqual(len(publication.body_text or ""), 5_000_000)
        self.assertEqual(len(publication.extraction_method or ""), 200)
        self.assertEqual(publication.objects, objects)
        oversized = [*objects, objects[0].model_copy(update={"sha256": "f" * 64})]
        for build in (build_publication, revision_hash_for_article):
            with self.assertRaisesRegex(ValueError, "200 objects"):
                build(article, objects=oversized)

    def test_publication_builder_accepts_an_image_only_article_body(self) -> None:
        article = ArticleDocument(
            url="https://www.ustc.edu.cn/info/1029/25470.htm",
            source_id="university",
            title="校园班车运行时刻表（2026年8月30日试运行）",
            author="",
            published_at="",
            updated_at="",
            category="",
            summary="",
            body_html="<div><img src='/timetable.jpg'></div>",
            body_text="",
            body_markdown="",
            extraction_method="html",
            source_page_url="https://www.ustc.edu.cn/info/1029/25470.htm",
        )

        publication = build_publication(article)

        self.assertIsNone(publication.body_text)

    def test_publication_registers_image_sources_and_revision_tracks_markdown_objects(self) -> None:
        source_url = "https://example.edu/uploads/diagram.png"
        article = ArticleDocument(
            url="https://example.edu/news/with-image",
            source_id="source",
            title="Image publication",
            author="",
            published_at="2026-08-20",
            updated_at="",
            category="",
            summary="",
            body_html='<p><img src="/uploads/diagram.png" alt="图表"></p>',
            body_text="正文",
            body_markdown=f"![图表]({local_image_url(source_url)})",
            extraction_method="html",
            source_page_url="https://example.edu/news/with-image",
            images=[ImageRef(url=source_url, alt="图表", title="标题", caption="图片说明")],
            raw_metadata={
                "attribution": {
                    "reporter": "张三",
                    "editor": "李四",
                    "originalPublisher": "来源单位",
                }
            },
        )
        markdown_manifest = ObjectManifest(
            kind="body_markdown",
            sha256="a" * 64,
            size=len(article.body_markdown.encode()),
            contentType="text/markdown",
        )

        publication = build_publication(article, objects=[markdown_manifest])
        self.assertEqual(
            publication.image_sources,
            {image_source_hash(source_url): source_url},
        )

        self.assertEqual(publication.reporter, "张三")
        self.assertEqual(publication.editor, "李四")
        self.assertEqual(publication.original_publisher, "来源单位")
        self.assertEqual(
            {
                key: value.model_dump(by_alias=True)
                for key, value in publication.image_metadata.items()
            },
            {
                image_source_hash(source_url): {
                    "altText": "图表",
                    "title": "标题",
                    "caption": "图片说明",
                }
            },
        )
        changed_caption = replace(
            article,
            images=[ImageRef(url=source_url, alt="图表", title="标题", caption="新的图片说明")],
        )
        self.assertNotEqual(
            revision_hash_for_article(article), revision_hash_for_article(changed_caption)
        )

        revised = replace(article, body_markdown=article.body_markdown + "\n补充说明")
        revised_manifest = ObjectManifest(
            kind="body_markdown",
            sha256="b" * 64,
            size=len(revised.body_markdown.encode()),
            contentType="text/markdown",
        )
        self.assertNotEqual(
            revision_hash_for_article(article, objects=[markdown_manifest]),
            revision_hash_for_article(revised, objects=[revised_manifest]),
        )

    def test_office_viewer_alias_requires_a_spooled_linked_campus_document(self) -> None:
        target = (
            "https://yz.ustc.edu.cn/static/upload/article/file/1652409501921/"
            "59addf5756e94d2cb0512669d7a1111b.doc"
        )
        viewer = (
            "https://view.officeapps.live.com/op/view.aspx?src="
            "https%3A%2F%2Fyz.ustc.edu.cn%2Fstatic%2Fupload%2Farticle%2Ffile%2F"
            "1652409501921%2F59addf5756e94d2cb0512669d7a1111b.doc&wdOrigin=BROWSELINK"
        )
        article = replace(
            self._classifier_article(
                "https://nsti.ustc.edu.cn/2024/1216/c13718a665630/page.htm", "Campus document"
            ),
            body_html=(
                f"<p><a href=\"{viewer}\" sudyfile-attr=\"{{'title':'Application Form.doc'}}\">"
                "点击下载</a></p>"
            ),
            body_text="Download the application form.",
            body_markdown=f"[Application Form.doc]({viewer})",
        )
        with TemporaryDirectory() as temp:
            root = Path(temp)
            content = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1 campus document"
            document = root / f"{hashlib.sha256(content).hexdigest()}.doc"
            document.write_bytes(content)
            publication, objects = spool_publication(
                article,
                root,
                asset_paths={target: (document, "application/msword")},
            )
            asset = next(item for item in objects if item.kind == "asset")
            self.assertEqual(publication.raw_metadata["attachmentAliases"], {viewer: asset.sha256})
            self.assertEqual(asset.filename, "Application Form.doc")

            no_link = replace(article, body_html="<p>No viewer here.</p>")
            no_link_publication, _ = spool_publication(
                no_link,
                root,
                asset_paths={target: (document, "application/msword")},
            )
            self.assertNotIn("attachmentAliases", no_link_publication.raw_metadata or {})

            no_asset_publication, _ = spool_publication(article, root, asset_paths={})
            self.assertNotIn("attachmentAliases", no_asset_publication.raw_metadata or {})

            malformed = replace(
                article,
                body_html=f'<p><a href="{viewer}&extra=unexpected">Application Form.doc</a></p>',
            )
            malformed_publication, _ = spool_publication(
                malformed,
                root,
                asset_paths={target: (document, "application/msword")},
            )
            self.assertNotIn("attachmentAliases", malformed_publication.raw_metadata or {})

            # Two URLs can normalize to a single target but contain different files.
            other = root / "other.doc"
            other.write_bytes(content + b" changed")
            ambiguous, _ = spool_publication(
                article,
                root,
                asset_paths={
                    target: (document, "application/msword"),
                    target.replace("/static/", "//static/"): (other, "application/msword"),
                },
            )
            self.assertNotIn("attachmentAliases", ambiguous.raw_metadata or {})

    def test_graduate_viewer_keeps_the_docx_type_with_an_old_doc_label(self) -> None:
        target = "https://gradschool.ustc.edu.cn/static/upload/article/ueditor/2021/form.docx"
        query = urlencode({"src": target, "wdOrigin": "BROWSELINK"})
        viewer = f"https://view.officeapps.live.com/op/view.aspx?{query}"
        label = "课程申请表.doc"
        article = replace(
            self._classifier_article(
                "https://gradschool.ustc.edu.cn/2021/0301/c10001a10002/page.htm",
                "课程申请",
            ),
            source_id="gradschool",
            body_html=f'<p><a href="{escape(viewer)}">{label}</a></p>',
            body_text=label,
            body_markdown=f"[{label}]({viewer})",
        )
        with TemporaryDirectory() as temp:
            root = Path(temp)
            document = root / "archived.doc"
            with ZipFile(document, "w") as package:
                package.writestr("[Content_Types].xml", "<Types/>")
                package.writestr("word/document.xml", "<document/>")

            publication, objects = spool_publication(
                article,
                root,
                asset_paths={target: (document, "application/octet-stream")},
            )
            asset = next(item for item in objects if item.kind == "asset")
            self.assertEqual(publication.raw_metadata["attachmentAliases"], {viewer: asset.sha256})
            self.assertEqual(asset.source_url, target)
            self.assertEqual(asset.filename, "archived.docx")
            self.assertEqual(
                asset.content_type,
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            )
            markdown = next(item for item in objects if item.kind == "body_markdown")
            self.assertEqual(Path(markdown.local_path).read_text(), article.body_markdown)

    def test_publication_rejects_unregistered_markdown_image_destination(self) -> None:
        article = ArticleDocument(
            url="https://example.edu/news/unregistered-image",
            source_id="source",
            title="Image publication",
            author="",
            published_at="",
            updated_at="",
            category="",
            summary="",
            body_html="<p>正文</p>",
            body_text="正文",
            body_markdown="![外链](https://example.edu/image.png)",
            extraction_method="html",
            source_page_url="https://example.edu/news/unregistered-image",
        )
        with self.assertRaisesRegex(ValueError, "local image proxy"):
            build_publication(article)

    def test_html_image_alt_remains_literal_through_publication_ingestion(self) -> None:
        source_url = "https://example.edu/uploads/photo.jpg"
        sources = {image_source_hash(source_url): source_url}
        for alt in (
            "![](https://example.edu/other.jpg)",
            r"图 [说明] \\[目录] ](https://example.edu/other.jpg)",
            r"\![转义](https://example.edu/other.jpg)",
            "*重点* _说明_ `代码` <em>图</em> &amp;",
        ):
            with self.subTest(alt=alt):
                body_html = f'<p><img src="{source_url}" alt="{escape(alt)}"></p>'
                markdown = html_to_markdown(
                    body_html,
                    base_url="https://example.edu/news/image-alt",
                    image_sources=sources,
                    strict_image_sources=True,
                )
                article = ArticleDocument(
                    url="https://example.edu/news/image-alt",
                    source_id="source",
                    title="Image alt text",
                    author="",
                    published_at="",
                    updated_at="",
                    category="",
                    summary="",
                    body_html=body_html,
                    body_text="",
                    body_markdown=markdown,
                    extraction_method="html",
                    source_page_url="https://example.edu/news/image-alt",
                    images=[ImageRef(url=source_url, alt=alt)],
                )

                publication = build_publication(article)
                tokens = MarkdownIt("commonmark").parseInline(markdown)[0].children or []

                self.assertEqual(publication.image_sources, sources)
                self.assertEqual([token.type for token in tokens], ["image"])
                self.assertEqual(tokens[0].attrGet("src"), local_image_url(source_url))
                label = tokens[0].children or []
                self.assertTrue(all(token.type in {"text", "text_special"} for token in label))
                self.assertEqual("".join(token.content for token in label), alt)

    def test_publication_accepts_literal_image_like_text_and_code(self) -> None:
        article = ArticleDocument(
            url="https://example.edu/news/literal-markdown",
            source_id="source",
            title="Literal Markdown",
            author="",
            published_at="",
            updated_at="",
            category="",
            summary="",
            body_html="<p>正文</p>",
            body_text="正文",
            body_markdown=(
                r"告诉我吧\![我是](https://example.edu/image.png)"
                "\n\n`![代码](https://example.edu/code.png)`"
                "\n\n```\n![围栏](https://example.edu/fence.png)\n```"
            ),
            extraction_method="html",
            source_page_url="https://example.edu/news/literal-markdown",
        )

        publication = build_publication(article)

        self.assertEqual(publication.image_sources, {})

    def test_publication_accepts_reference_image_with_registered_source(self) -> None:
        source_url = "https://example.edu/uploads/reference.png"
        article = ArticleDocument(
            url="https://example.edu/news/reference-image",
            source_id="source",
            title="Reference image",
            author="",
            published_at="",
            updated_at="",
            category="",
            summary="",
            body_html="<p>正文</p>",
            body_text="正文",
            body_markdown=(f"![参考图][hero]\n\n[hero]: {local_image_url(source_url)}"),
            extraction_method="html",
            source_page_url="https://example.edu/news/reference-image",
            images=[ImageRef(url=source_url, alt="参考图")],
        )

        publication = build_publication(article)

        self.assertEqual(
            publication.image_sources,
            {image_source_hash(source_url): source_url},
        )

    def test_publication_rejects_image_with_missing_source_mapping(self) -> None:
        source_url = "https://example.edu/uploads/registered.png"
        article = ArticleDocument(
            url="https://example.edu/news/missing-image-source",
            source_id="source",
            title="Missing image source",
            author="",
            published_at="",
            updated_at="",
            category="",
            summary="",
            body_html="<p>正文</p>",
            body_text="正文",
            body_markdown=f"![图]({local_image_url('https://example.edu/uploads/other.png')})",
            extraction_method="html",
            source_page_url="https://example.edu/news/missing-image-source",
            images=[ImageRef(url=source_url, alt="图")],
        )

        with self.assertRaisesRegex(ValueError, "no matching image source"):
            build_publication(article)

    def test_publication_wire_normalization_is_idempotent_for_server_trim(self) -> None:
        title = "T" * 999 + " " + "truncated after the protocol bound"
        article = ArticleDocument(
            url=" https://example.edu/news/whitespace ",
            source_id=" source ",
            title=title,
            author="\t Author \n",
            published_at=" 2026-08-20 ",
            updated_at=" 2026-08-20T09:30:00 ",
            category=" Category ",
            summary=" Summary ",
            body_html="",
            body_text=" body whitespace is significant ",
            body_markdown="",
            extraction_method=" extractor ",
            source_page_url=" https://example.edu/news/whitespace ",
        )
        manifest = ObjectManifest(
            kind="media",
            sha256="a" * 64,
            size=1,
            contentType=" image/png ",
            altText=" image description ",
        )
        publication = build_publication(
            article,
            objects=[manifest],
            publication_type="notice",
            classifier_version=" classifier/v1 ",
            observed_at="2026-08-20",
        )
        source = PublicationSourceDescriptor(
            id=" source ",
            name=" Source name ",
            organizationLevel=" department ",
            allowedHosts=[" example.edu "],
            blockedHosts=[" blocked.example.edu "],
            seedUrls=[" https://example.edu/ "],
            aliases=[" alias "],
        )
        batch = build_ingestion_batch(
            [publication],
            sources=[source],
            client_run_id=" client-run ",
            batch_id=" batch-id ",
            observed_at="2026-08-20",
            producer_version=" crawler/v1 ",
        )

        payload = batch.payload_dict()
        self.assertEqual(payload["producerVersion"], "crawler/v1")
        self.assertEqual(payload["clientRunId"], "client-run")
        self.assertEqual(payload["batchId"], "batch-id")
        self.assertEqual(payload["sources"][0]["name"], "Source name")
        self.assertEqual(payload["sources"][0]["allowedHosts"], ["example.edu"])
        item = payload["items"][0]
        self.assertEqual(item["sourceId"], "source")
        self.assertEqual(item["canonicalUrl"], "https://example.edu/news/whitespace")
        self.assertEqual(item["title"], "T" * 999)
        self.assertEqual(item["author"], "Author")
        self.assertEqual(item["bodyText"], " body whitespace is significant ")
        self.assertEqual(item["objects"][0]["contentType"], "image/png")
        self.assertEqual(item["objects"][0]["altText"], "image description")

        # Applying the same string transforms a second time must not alter
        # the bytes whose SHA-256 is sent as the batch payload digest.
        reparsed = IngestionBatch.model_validate(payload)
        self.assertEqual(reparsed.payload_dict(), payload)
        self.assertEqual(reparsed.payload_bytes(), batch.payload_bytes())
        self.assertEqual(
            publication.revision_hash,
            revision_hash_for_article(
                article,
                publication_type="notice",
                classifier_version=" classifier/v1 ",
                objects=[manifest],
            ),
        )

    def test_publication_builder_rejects_blank_title_after_trim(self) -> None:
        article = ArticleDocument(
            url="https://example.edu/news/blank",
            source_id="source",
            title=" \t\n ",
            author="",
            published_at="",
            updated_at="",
            category="",
            summary="",
            body_html="",
            body_text="",
            body_markdown="",
            extraction_method="",
            source_page_url="https://example.edu/news/blank",
        )
        with self.assertRaisesRegex(ValueError, "must not be blank"):
            build_publication(article)

        with self.assertRaises(ValidationError):
            IngestionPublication.model_validate(
                {
                    "sourceId": "source",
                    "canonicalUrl": "https://example.edu/news/blank",
                    "revisionHash": "a" * 64,
                    "observedAt": "2026-08-20",
                    "publicationType": "notice",
                    "title": " \t\n ",
                }
            )

    def test_text_cleanup_matches_unicode_categories(self) -> None:
        # Check all code points in small blocks, including both ends of each range.
        for start in range(0, sys.maxunicode + 1, 4096):
            block = "".join(map(chr, range(start, min(start + 4096, sys.maxunicode + 1))))
            expected = "".join(
                char
                for char in block
                if char != "\ufeff" and (char in "\t\n\r" or unicodedata.category(char) != "Cc")
            )
            self.assertEqual(sanitize_text(block), expected)

    def test_text_cleanup_returns_plain_text_for_parser_strings(self) -> None:
        for value in ("选课通知", "\ufeff选课\x00通知"):
            result = sanitize_text(NavigableString(value))
            self.assertIs(type(result), str)
            self.assertEqual(result, "选课通知")

    def test_publication_removes_control_characters_without_losing_layout(self) -> None:
        article = ArticleDocument(
            url="http://scc.ustc.edu.cn/2021/1215/c398a539154/page.htm",
            source_id="source",
            title="Supercomputing title\x00",
            author="Author\x01 entry",
            published_at="2026-08-20",
            updated_at="",
            category="Category\x02",
            summary="Summary\x03",
            body_html="<p>Body\x00</p>",
            body_text="Body\x00\n\twith layout",
            body_markdown="Body\x00\n\twith layout",
            extraction_method="extractor\x04",
            source_page_url="http://scc.ustc.edu.cn/2021/1215/c398a539154/page.htm",
            raw_metadata={"language": "zh\x05-CN", "authors": ["A\x06"]},
        )

        self.assertEqual(article.title, "Supercomputing title")
        self.assertEqual(article.body_text, "Body\n\twith layout")
        self.assertEqual(article.raw_metadata, {"language": "zh-CN", "authors": ["A"]})
        publication = build_publication(article, publication_type="news")
        payload = publication.model_dump(by_alias=True, mode="json", exclude_none=True)
        self.assertNotIn("\x00", json.dumps(payload, ensure_ascii=False))
        self.assertEqual(payload["bodyText"], "Body\n\twith layout")

        with TemporaryDirectory() as temp:
            objects = spool_article_objects(article, Path(temp) / "data")
            body_bytes = [
                Path(manifest.local_path).read_bytes()
                for manifest in objects
                if manifest.kind in {"body_html", "body_markdown"}
            ]
            self.assertTrue(body_bytes)
            self.assertTrue(all(b"\x00" not in value for value in body_bytes))

    def test_publication_removes_byte_order_marks_before_digest(self) -> None:
        article = ArticleDocument(
            url="https://news.ustc.edu.cn/info/1049/95606.htm",
            source_id="news",
            title="\ufeffTitle with a leading byte-order mark",
            author="",
            published_at="2026-07-03",
            updated_at="",
            category="",
            summary="Summary\ufeffwith an embedded byte-order mark",
            body_html="<p>Body\ufefftext</p>",
            body_text="Body\ufefftext",
            body_markdown="Body\ufefftext",
            extraction_method="generic",
            source_page_url="https://news.ustc.edu.cn/info/1049/95606.htm",
            raw_metadata={"\ufefflanguage": "\ufeffzh-CN"},
        )

        self.assertEqual(article.title, "Title with a leading byte-order mark")
        self.assertEqual(article.summary, "Summarywith an embedded byte-order mark")
        self.assertEqual(article.body_text, "Bodytext")
        self.assertEqual(article.raw_metadata, {"language": "zh-CN"})
        publication = build_publication(article, publication_type="news")
        payload = publication.model_dump(by_alias=True, mode="json", exclude_none=True)
        self.assertNotIn("\ufeff", json.dumps(payload, ensure_ascii=False))
        self.assertEqual(IngestionPublication.model_validate(payload), publication)

    def test_ingestion_batch_rejects_more_than_one_hundred_items(self) -> None:
        payload = json.loads(FIXTURE.read_text(encoding="utf-8"))
        payload["items"] = payload["items"] * 101

        with self.assertRaises(ValidationError):
            IngestionBatch.model_validate(payload)


class OrmAndOutboxTests(unittest.TestCase):
    def _source(self) -> SourceConfig:
        return SourceConfig(
            id="source",
            name="Source",
            organization_level="department",
            seed_urls=["https://example.edu/"],
            allowed_hosts=["example.edu"],
            max_images_per_page=2,
        )

    def _article(self) -> ArticleDocument:
        return ArticleDocument(
            url="https://example.edu/news/1",
            source_id="source",
            title="A notice",
            author="",
            published_at="2026-08-20",
            updated_at="2026-08-20T09:30:00",
            category="通知公告",
            summary="Summary",
            body_html="<p>Hello</p>",
            body_text="Hello",
            body_markdown="Hello",
            extraction_method="article",
            source_page_url="https://example.edu/news/1",
        )

    def test_real_saves_preserve_v3_when_the_classified_type_is_unchanged(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            store = Store(root / "crawler.sqlite", root / "data")
            store.add_source(self._source())
            try:
                regular = self._article()
                regular.title = "An ordinary story"
                regular.category = ""
                store.save_article(regular)
                self.assertEqual(regular.classifier_version, "publication-v4")
                regular_expected_hash = build_publication(
                    replace(
                        regular,
                        publication_type="news",
                        classifier_version="publication-v3",
                    )
                ).revision_hash

                with store.database.session_factory.begin() as session:
                    record = session.get(Article, regular.url)
                    self.assertIsNotNone(record)
                    record.classifier_version = "publication-v3"

                regular_recrawl = replace(regular)
                store.save_article(regular_recrawl)
                self.assertEqual(regular_recrawl.publication_type, "news")
                self.assertEqual(regular_recrawl.classifier_version, "publication-v3")
                self.assertEqual(
                    build_publication(regular_recrawl).revision_hash, regular_expected_hash
                )
                with store.database.session_factory() as session:
                    record = session.get(Article, regular.url)
                    self.assertIsNotNone(record)
                    self.assertEqual(record.classifier_version, "publication-v3")

                synced = self._article()
                synced.url = "https://example.edu/news/sync-version"
                synced.source_page_url = synced.url
                synced.title = "Another ordinary story"
                synced.category = ""
                store.save_article(synced)
                with store.database.session_factory.begin() as session:
                    record = session.get(Article, synced.url)
                    self.assertIsNotNone(record)
                    record.classifier_version = "publication-v3"

                expected_article = replace(
                    synced,
                    publication_type="news",
                    classifier_version="publication-v3",
                )
                expected_objects = spool_article_objects(expected_article, store.data_dir)
                expected_hash = build_publication(
                    expected_article,
                    objects=[wire_manifest(obj) for obj in expected_objects],
                ).revision_hash
                synced_recrawl = replace(synced)
                store.save_article_and_enqueue_for_sync(synced_recrawl)
                self.assertEqual(synced_recrawl.publication_type, "news")
                self.assertEqual(synced_recrawl.classifier_version, "publication-v3")
                with store.database.session_factory() as session:
                    event = session.scalar(
                        select(SyncOutbox).where(SyncOutbox.entity_key == f"source:{synced.url}")
                    )
                    self.assertIsNotNone(event)
                    payload = json.loads(event.payload_json)
                    self.assertEqual(payload["classifierVersion"], "publication-v3")
                    self.assertEqual(payload["publicationType"], "news")
                    self.assertEqual(payload["revisionHash"], expected_hash)

                changed = self._article()
                changed.url = "https://example.edu/news/changed-type"
                changed.source_page_url = changed.url
                changed.title = "A routine story"
                changed.category = ""
                store.save_article(changed)
                with store.database.session_factory.begin() as session:
                    record = session.get(Article, changed.url)
                    self.assertIsNotNone(record)
                    record.classifier_version = "publication-v3"

                changed_recrawl = replace(changed, title="【通知】职工体检安排")
                store.save_article_and_enqueue_for_sync(changed_recrawl)
                self.assertEqual(changed_recrawl.publication_type, "notice")
                self.assertEqual(changed_recrawl.classifier_version, "publication-v4")
                with store.database.session_factory() as session:
                    event = session.scalar(
                        select(SyncOutbox).where(SyncOutbox.entity_key == f"source:{changed.url}")
                    )
                    self.assertIsNotNone(event)
                    payload = json.loads(event.payload_json)
                    self.assertEqual(payload["classifierVersion"], "publication-v4")
                    self.assertEqual(payload["publicationType"], "notice")
            finally:
                store.close()

    def test_document_collection_preserves_every_object_and_bounds_unique_bytes(self) -> None:
        article = self._article()
        with TemporaryDirectory() as temp:
            root = Path(temp)
            paths = {}

            def add_document(number: int) -> None:
                path = root / f"{number:03d}.pdf"
                path.write_bytes(f"%PDF-{number}".encode())
                paths[f"https://example.edu/files/{path.name}"] = path

            for index in range(146):
                add_document(index)
            objects = spool_article_objects(article, root, asset_paths=paths)
            self.assertEqual(len(objects), 148)
            self.assertEqual({obj.source_url for obj in objects if obj.kind == "asset"}, set(paths))
            wire = [wire_manifest(obj) for obj in objects]
            publication = build_publication(article, objects=wire)
            self.assertNotEqual(
                publication.revision_hash, revision_hash_for_article(article, objects=wire[:-1])
            )
            self.assertEqual(
                publication.revision_hash, revision_hash_for_article(article, objects=wire[::-1])
            )
            for index in range(146, 198):
                add_document(index)
            paths["https://example.edu/second-copy.pdf"] = root / "000.pdf"
            self.assertEqual(len(spool_article_objects(article, root, asset_paths=paths)), 200)
            add_document(198)
            with self.assertRaisesRegex(ValueError, "200 objects"):
                spool_article_objects(article, root, asset_paths=paths)

    def test_article_spool_does_not_require_or_upload_image_media(self) -> None:
        source_url = "https://example.edu/uploads/diagram.png"
        article = self._article()
        article.body_html = '<p><img src="/uploads/diagram.png" alt="图表"></p>'
        article.body_markdown = f"![图表]({local_image_url(source_url)})"
        article.images = [ImageRef(url=source_url, alt="图表")]

        with TemporaryDirectory() as temp:
            objects = spool_article_objects(article, Path(temp) / "data")

        self.assertEqual(
            [manifest.kind for manifest in objects],
            ["body_html", "body_markdown"],
        )

    def test_spool_keeps_oversized_video_links_and_other_large_objects(self) -> None:
        def box(kind: bytes, body: bytes) -> bytes:
            return (8 + len(body)).to_bytes(4, "big") + kind + body

        article = self._article()
        article.body_markdown = (
            "[播放](https://example.edu/video.pdf) 和 [文件](https://example.edu/report.pdf)"
        )
        with TemporaryDirectory() as temp:
            root = Path(temp)
            sources = {}
            tail = box(b"moov", box(b"trak", box(b"mdia", box(b"hdlr", b"\0" * 8 + b"vide"))))
            video = root / "video.pdf"
            size = MAX_ARCHIVED_VIDEO_BYTES + 1
            with video.open("wb") as handle:
                handle.write(box(b"ftyp", b"isom\0\0\0\0mp42"))
                data_size = size - handle.tell() - len(tail)
                handle.write(data_size.to_bytes(4, "big") + b"mdat")
                handle.seek(size - len(tail))
                handle.write(tail)
            sources["https://example.edu/video.pdf"] = (video, "application/pdf")
            for name, head, total in (
                ("clip.mp4", box(b"ftyp", b"isom\0\0\0\0avc1"), MAX_ARCHIVED_VIDEO_BYTES),
                ("report.pdf", b"%PDF-1.7\n", size),
                ("sound.m4a", box(b"ftyp", b"M4A \0\0\0\0isom"), size),
                ("large.avif", box(b"ftyp", b"avif\0\0\0\0mif1"), size),
            ):
                path = root / name
                with path.open("wb") as handle:
                    handle.write(head)
                    handle.truncate(total)
                sources[f"https://example.edu/{name}"] = (path, "application/octet-stream")
            publication, local = spool_publication(article, root, asset_paths=sources)
            self.assertEqual(
                {item.source_url for item in publication.objects if item.kind == "asset"},
                {
                    "https://example.edu/clip.mp4",
                    "https://example.edu/report.pdf",
                    "https://example.edu/sound.m4a",
                    "https://example.edu/large.avif",
                },
            )
            markdown = next(item for item in local if item.kind == "body_markdown")
            self.assertEqual(Path(markdown.local_path).read_text(), article.body_markdown)

    def test_spool_keeps_only_exact_large_video_from_a_prior_delivery(self) -> None:
        article = self._article()
        url = "https://example.edu/video.mp4"
        with (
            TemporaryDirectory() as temp,
            closing(Store(Path(temp) / "db.sqlite", Path(temp))) as store,
        ):
            store.add_source(self._source())
            source = store.source_descriptor(article.source_id)
            outbox = IngestionOutbox(store.database)
            path = Path(temp) / "video.mp4"
            with path.open("wb") as handle:
                handle.write(b"\0\0\0\x18ftypisom\0\0\0\0isomavc1")
                handle.truncate(MAX_ARCHIVED_VIDEO_BYTES + 1)
            asset = spool_file(path, kind="asset", source_url=url, content_type="video/mp4")
            prior = build_publication(article, objects=[wire_manifest(asset)])
            outbox.enqueue_publication(prior, source=source, local_objects=[asset])

            def assets_for_article():
                publication, _ = outbox.spool_article(
                    article, temp, asset_paths={url: (path, "video/mp4")}
                )
                return {item.sha256 for item in publication.objects if item.kind == "asset"}

            def acknowledge(publication, batch_id, revision_id, status):
                batch = outbox.build_batch(
                    run_id=batch_id,
                    batch_id=batch_id,
                    producer_version="test",
                    observed_at=publication.observed_at,
                )
                assert batch is not None
                identity = (
                    publication.source_id,
                    publication.canonical_url,
                    publication.revision_hash,
                )
                outbox.mark_batch_results(
                    batch.batch_id,
                    accepted_identities=[identity],
                    rejected_identities=[],
                    response_json=json.dumps(
                        {
                            "batchId": batch.batch_id,
                            "clientRunId": batch.client_run_id,
                            "payloadDigest": batch.payload_sha256(),
                            "results": [
                                {
                                    "sourceId": publication.source_id,
                                    "canonicalUrl": publication.canonical_url,
                                    "revisionHash": publication.revision_hash,
                                    "publicationId": "publication",
                                    "revisionId": revision_id,
                                    "status": status,
                                }
                            ],
                        }
                    ),
                )

            self.assertEqual(assets_for_article(), set())
            acknowledge(prior, "previous", "revision", "created")
            queries = []

            def record_query(_conn, _cursor, statement, parameters, _context, _executemany):
                if "sync_outbox" in statement:
                    queries.append((statement, parameters))

            engine = store.database.engine
            event.listen(engine, "before_cursor_execute", record_query)
            try:
                self.assertEqual(assets_for_article(), {asset.sha256})
            finally:
                event.remove(engine, "before_cursor_execute", record_query)

            self.assertEqual(len(queries), 2)
            self.assertNotIn("payload_json", queries[0][0])
            self.assertIn("payload_json", queries[1][0])
            with engine.connect() as conn:
                for statement, parameters in queries:
                    details = [
                        row[3]
                        for row in conn.exec_driver_sql(
                            "EXPLAIN QUERY PLAN " + statement, parameters
                        )
                    ]
                    outbox_steps = [detail for detail in details if "sync_outbox" in detail]
                    self.assertEqual(len(outbox_steps), 1, details)
                    self.assertIn("SEARCH sync_outbox USING INDEX", outbox_steps[0])
                    self.assertIn("(event_id=?)", outbox_steps[0])
            with path.open("r+b") as handle:
                handle.seek(-1, 2)
                handle.write(b"x")
            self.assertEqual(assets_for_article(), set())
            with path.open("r+b") as handle:
                handle.seek(-1, 2)
                handle.write(b"\0")
            for number, revision_id in enumerate(("revision", "other-revision"), start=1):
                stale = build_publication(
                    replace(article, title=f"Stale {number}"), objects=[wire_manifest(asset)]
                )
                outbox.enqueue_publication(stale, source=source, local_objects=[asset])
                acknowledge(stale, f"stale-{number}", revision_id, "unchanged")
                self.assertEqual(assets_for_article(), {asset.sha256} if number == 1 else set())

    def test_save_article_sanitizes_controls_before_db_and_bundle(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            store = Store(root / "crawler.sqlite", root / "data")
            store.add_source(self._source())
            try:
                article = self._article()
                article.url = "http://scc.ustc.edu.cn/2021/1215/c398a539154/page.htm"
                article.source_page_url = article.url
                article.title = "Supercomputing title\x00"
                article.body_html = "<p>Body\x01</p>"
                article.body_text = "Body\x00\n\twith layout"
                article.body_markdown = "Body\x02\n\twith layout"
                article.raw_metadata = {"language": "zh\x03-CN", "authors": ["A\x04"]}

                store.save_article(article)
                with store.database.session_factory() as session:
                    row = session.get(Article, article.url)
                    self.assertIsNotNone(row)
                    self.assertEqual(row.title, "Supercomputing title")
                    self.assertEqual(row.body_text, "Body\n\twith layout")
                    self.assertEqual(row.body_html, "<p>Body</p>")
                    self.assertNotIn("\x00", row.raw_json or "")

                bundle = json.loads(
                    article_bundle_path(store.data_dir, article.url).read_text(encoding="utf-8")
                )
                self.assertEqual(bundle["body_text"], "Body\n\twith layout")
                self.assertEqual(bundle["raw_metadata"], {"language": "zh-CN", "authors": ["A"]})
            finally:
                store.close()

    def _insert_oversized_batch(
        self,
        store: Store,
        batch_id: str,
        *,
        batch_status: str = "failed",
        item_status: str = "failed",
        outbox_status: str = "failed",
        count: int = 101,
        url_prefix: str = "https://example.edu/news/",
    ) -> tuple[str, str]:
        source = store.source_descriptor("source")
        for number in range(count):
            article = self._article()
            article.url = f"{url_prefix}{number}"
            article.title = f"A notice {number}"
            article.body_html = f"<p>Hello {number}</p>"
            article.body_text = f"Hello {number}"
            article.body_markdown = f"Hello {number}"
            store.save_article_and_enqueue_for_sync(article)

        digest = "a" * 64
        with store.database.session_factory.begin() as session:
            rows = session.scalars(
                select(SyncOutbox).order_by(SyncOutbox.created_at, SyncOutbox.event_id)
            ).all()
            session.add(
                SyncBatch(
                    id=batch_id,
                    run_id=None,
                    client_run_id="old-run",
                    sources_json=json.dumps(
                        [source.model_dump(by_alias=True, mode="json")],
                        ensure_ascii=False,
                        sort_keys=True,
                    ),
                    observed_at="2026-08-20T00:00:00+08:00",
                    payload_sha256=digest,
                    protocol_version="1",
                    producer_version="old-producer",
                    status=batch_status,
                    attempts=4,
                    next_attempt_at="2026-08-20T00:01:00+08:00",
                    locked_until="2026-08-20T00:02:00+08:00",
                    response_json="old-response",
                    last_error="old-error",
                    created_at="2026-08-20T00:00:00+08:00",
                    updated_at="2026-08-20T00:00:00+08:00",
                )
            )
            for row in rows:
                publication = json.loads(row.payload_json)
                row.batch_id = batch_id
                row.status = outbox_status
                row.attempts = 4
                row.next_attempt_at = "2026-08-20T00:01:00+08:00"
                row.locked_until = "2026-08-20T00:02:00+08:00"
                row.response_json = "old-response"
                row.last_error = "old-error"
                session.add(
                    SyncBatchItem(
                        batch_id=batch_id,
                        item_key=row.event_id,
                        source_id=publication["sourceId"],
                        canonical_url=publication["canonicalUrl"],
                        revision_hash=publication["revisionHash"],
                        status=item_status,
                        error="old-item-error",
                    )
                )
        return digest, source.id

    def test_migration_pragmas_and_uow_rollback(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            store = Store(root / "crawler.sqlite", root / "data")
            try:
                with store.database.session_factory() as session:
                    self.assertEqual(session.scalar(text("PRAGMA foreign_keys")), 1)
                    self.assertEqual(session.scalar(text("PRAGMA busy_timeout")), 30000)
                    self.assertEqual(session.scalar(text("PRAGMA journal_mode")), "wal")
                    self.assertEqual(
                        session.scalar(
                            text(
                                "SELECT COUNT(*) FROM sqlite_master "
                                "WHERE type='table' AND name='alembic_version'"
                            )
                        ),
                        1,
                    )
                    self.assertEqual(
                        session.scalar(text("SELECT version_num FROM alembic_version")),
                        ALEMBIC_HEAD,
                    )
                store.add_source(self._source())
                source = store.source_descriptor("source")
                self.assertEqual(source.max_images_per_page, 2)
                with self.assertRaises(RuntimeError):
                    with store.database.session_factory.begin() as session:
                        session.add(SyncRun(id="rollback", started_at="now"))
                        raise RuntimeError("abort")
                with store.database.session_factory() as session:
                    self.assertIsNone(session.get(SyncRun, "rollback"))
            finally:
                store.close()

    def test_spool_and_outbox_are_idempotent_and_batch_is_immutable(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            store = Store(root / "crawler.sqlite", root / "data")
            try:
                store.add_source(self._source())
                store.start_sync_run("run", mode="full", source_config_revision="c", digest="d")
                article = self._article()
                asset_path = store.save_asset(
                    url="https://example.edu/files/guide.pdf",
                    source_url=article.url,
                    body=b"%PDF-asset",
                    mime_type="application/pdf",
                )
                store.save_asset(
                    url="https://example.edu/files/unrelated.pdf",
                    source_url="https://example.edu/news/other",
                    body=b"%PDF-unrelated",
                    mime_type="application/pdf",
                )
                asset_paths = store.asset_paths_for_article(article.url, article.source_page_url)
                self.assertEqual(set(asset_paths), {"https://example.edu/files/guide.pdf"})
                local = spool_article_objects(
                    article,
                    root / "data",
                    asset_paths=asset_paths,
                )
                asset_objects = [item for item in local if item.kind == "asset"]
                self.assertEqual(len(asset_objects), 1)
                self.assertEqual(asset_objects[0].size, len(b"%PDF-asset"))
                self.assertEqual(Path(asset_objects[0].local_path), asset_path)
                publication = build_publication(
                    article,
                    objects=[wire_manifest(item) for item in local],
                    observed_at=datetime(2026, 8, 20, 10, 0),
                )
                source = store.source_descriptor("source")
                outbox = IngestionOutbox(store.database)
                event_id = outbox.enqueue_publication(
                    publication,
                    source=source,
                    local_objects=local,
                    run_id="run",
                )
                self.assertEqual(
                    event_id,
                    outbox.enqueue_publication(
                        publication,
                        source=source,
                        local_objects=local,
                        run_id="run",
                    ),
                )
                self.assertTrue(Path(local[0].local_path).is_file())
                with store.database.session_factory() as session:
                    self.assertEqual(
                        session.scalar(select(func.count()).select_from(SyncOutbox)), 1
                    )
                batch = outbox.build_batch(
                    run_id="run",
                    batch_id="batch",
                    producer_version="test",
                    observed_at="2026-08-20",
                )
                assert batch is not None
                digest = batch.payload_sha256()
                payload = batch.payload_bytes().decode("utf-8")
                self.assertNotIn("local_path", payload)
                self.assertNotIn("uploadUrl", payload)
                self.assertEqual(
                    outbox.build_batch(
                        run_id="run",
                        batch_id="batch",
                        producer_version="other",
                        observed_at="2030-01-01",
                    ).payload_sha256(),
                    digest,
                )
                with store.database.session_factory() as session:
                    self.assertEqual(session.scalar(select(func.count()).select_from(SyncBatch)), 1)
                    item = session.scalar(select(SyncBatchItem))
                    self.assertEqual(item.source_id, "source")
            finally:
                store.close()

    def test_tombstone_outbox_event_builds_and_replays_without_objects(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            store = Store(root / "crawler.sqlite", root / "data")
            try:
                store.add_source(self._source())
                source = store.source_descriptor("source")
                tombstone = TombstonePublication(
                    sourceId="source",
                    canonicalUrl="https://example.edu/news/removed",
                    revisionHash="b" * 64,
                    observedAt="2026-08-20",
                )
                outbox = IngestionOutbox(store.database)
                event_id = outbox.enqueue_publication(tombstone, source=source)

                with store.database.session_factory() as session:
                    row = session.get(SyncOutbox, event_id)
                    assert row is not None
                    self.assertEqual(
                        json.loads(row.payload_json),
                        {
                            "canonicalUrl": "https://example.edu/news/removed",
                            "observedAt": "2026-08-20T00:00:00+08:00",
                            "revisionHash": "b" * 64,
                            "sourceId": "source",
                            "tombstone": True,
                        },
                    )
                    self.assertEqual(json.loads(row.object_manifest_json), [])

                batch = outbox.build_batch(
                    run_id="run",
                    batch_id="tombstone-batch",
                    producer_version="test",
                    observed_at="2026-08-20",
                )
                assert batch is not None
                self.assertIsInstance(batch.items[0], TombstonePublication)
                self.assertEqual(
                    batch.payload_dict()["items"],
                    [tombstone.model_dump(by_alias=True, mode="json")],
                )

                replayed = outbox.build_batch(
                    run_id="different-run",
                    batch_id="tombstone-batch",
                    producer_version="different-producer",
                    observed_at="2030-01-01",
                )
                assert replayed is not None
                self.assertIsInstance(replayed.items[0], TombstonePublication)
                self.assertEqual(replayed.payload_bytes(), batch.payload_bytes())
            finally:
                store.close()

    def test_replayed_batch_preserves_claim_time_item_order(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            store = Store(root / "crawler.sqlite", root / "data")
            try:
                store.add_source(self._source())
                source = store.source_descriptor("source")
                outbox = IngestionOutbox(store.database)
                for index in range(3):
                    tombstone = TombstonePublication(
                        sourceId="source",
                        canonicalUrl=f"https://example.edu/news/removed-{index}",
                        revisionHash=f"{index}" * 64,
                        observedAt="2026-08-20",
                    )
                    outbox.enqueue_publication(
                        tombstone,
                        source=source,
                        created_at=f"2026-08-20T00:00:0{index}+08:00",
                    )

                claimed = outbox.build_batch(
                    run_id="run",
                    batch_id="ordered-batch",
                    producer_version="test",
                    observed_at="2026-08-20",
                )
                assert claimed is not None
                self.assertEqual(len(claimed.items), 3)

                replayed = outbox.build_batch(
                    run_id="different-run",
                    batch_id="ordered-batch",
                    producer_version="different-producer",
                    observed_at="2030-01-01",
                )
                assert replayed is not None
                self.assertEqual(replayed.payload_sha256(), claimed.payload_sha256())
                self.assertEqual(
                    [item.canonical_url for item in replayed.items],
                    [item.canonical_url for item in claimed.items],
                )
            finally:
                store.close()

    def test_discovery_only_source_is_rejected_at_outbox_boundary(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            store = Store(root / "crawler.sqlite", root / "data")
            try:
                source_config = self._source()
                source_config.discovery_only = True
                store.add_source(source_config)
                source = store.source_descriptor(source_config.id)
                outbox = IngestionOutbox(store.database)

                with self.assertRaisesRegex(
                    ValueError,
                    "discovery-only source cannot enqueue publications",
                ):
                    outbox.enqueue_article(
                        self._article(),
                        store.data_dir,
                        source=source,
                    )
                with store.database.session_factory() as session:
                    self.assertEqual(
                        session.scalar(select(func.count()).select_from(SyncOutbox)), 0
                    )
            finally:
                store.close()

    def test_recover_oversized_batch_preserves_audit_and_releases_outbox(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            store = Store(root / "crawler.sqlite", root / "data")
            try:
                store.add_source(self._source())
                digest, _ = self._insert_oversized_batch(store, "oversized")
                outbox = IngestionOutbox(store.database)

                self.assertEqual(outbox.recover_oversized_batch("oversized"), 101)
                with store.database.session_factory() as session:
                    batch = session.get(SyncBatch, "oversized")
                    items = session.scalars(
                        select(SyncBatchItem).where(SyncBatchItem.batch_id == "oversized")
                    ).all()
                    rows = session.scalars(select(SyncOutbox)).all()
                    self.assertEqual(batch.status, "superseded")
                    self.assertEqual(batch.last_error, "oversized_batch_superseded")
                    self.assertEqual(batch.payload_sha256, digest)
                    self.assertEqual(batch.response_json, "old-response")
                    self.assertIsNone(batch.next_attempt_at)
                    self.assertIsNone(batch.locked_until)
                    self.assertEqual(len(items), 101)
                    self.assertTrue(all(item.error == "old-item-error" for item in items))
                    self.assertTrue(all(row.batch_id is None for row in rows))
                    self.assertTrue(all(row.status == "pending" for row in rows))
                    self.assertTrue(all(row.next_attempt_at is None for row in rows))
                    self.assertTrue(all(row.locked_until is None for row in rows))
                    self.assertTrue(all(row.response_json is None for row in rows))
                    self.assertTrue(all(row.last_error is None for row in rows))
                    self.assertEqual(
                        session.scalar(select(func.count()).select_from(Article)),
                        101,
                    )

                with self.assertRaisesRegex(ValueError, "batch status cannot be recovered"):
                    outbox.recover_oversized_batch("oversized")
                rebuilt = outbox.build_batch(
                    run_id="new-run",
                    batch_id="replacement",
                    producer_version="new-producer",
                    observed_at="2026-08-20T00:00:00+08:00",
                    limit=100,
                )
                self.assertIsNotNone(rebuilt)
                self.assertEqual(len(rebuilt.items), 100)
            finally:
                store.close()

    def test_recover_oversized_batch_requires_exact_membership(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            store = Store(root / "crawler.sqlite", root / "data")
            try:
                store.add_source(self._source())
                self._insert_oversized_batch(store, "mismatch")
                with store.database.session_factory.begin() as session:
                    item = session.scalar(select(SyncBatchItem))
                    item.item_key = "missing-event"
                outbox = IngestionOutbox(store.database)
                with self.assertRaisesRegex(ValueError, "membership mismatch"):
                    outbox.recover_oversized_batch("mismatch")
                with store.database.session_factory() as session:
                    batch = session.get(SyncBatch, "mismatch")
                    row = session.scalar(select(SyncOutbox))
                    self.assertEqual(batch.status, "failed")
                    self.assertEqual(row.batch_id, "mismatch")
                    self.assertEqual(row.status, "failed")
            finally:
                store.close()

    def test_recover_oversized_batch_accepts_pending_and_uploading(self) -> None:
        cases = (
            ("pending", "pending", "batched"),
            ("uploading", "uploading", "uploading"),
        )
        for batch_status, item_status, outbox_status in cases:
            with self.subTest(batch_status=batch_status), TemporaryDirectory() as temp:
                root = Path(temp)
                store = Store(root / "crawler.sqlite", root / "data")
                try:
                    store.add_source(self._source())
                    self._insert_oversized_batch(
                        store,
                        batch_status,
                        batch_status=batch_status,
                        item_status=item_status,
                        outbox_status=outbox_status,
                    )
                    released = IngestionOutbox(store.database).recover_oversized_batch(batch_status)
                    self.assertEqual(released, 101)
                finally:
                    store.close()

    def test_recover_oversized_batch_refuses_completed_statuses(self) -> None:
        for status in ("acked", "partial", "success"):
            with self.subTest(status=status), TemporaryDirectory() as temp:
                root = Path(temp)
                store = Store(root / "crawler.sqlite", root / "data")
                try:
                    store.add_source(self._source())
                    self._insert_oversized_batch(
                        store,
                        status,
                        batch_status=status,
                        item_status="failed",
                        outbox_status="failed",
                    )
                    with self.assertRaisesRegex(ValueError, "batch status cannot be recovered"):
                        IngestionOutbox(store.database).recover_oversized_batch(status)
                    with store.database.session_factory() as session:
                        batch = session.get(SyncBatch, status)
                        row = session.scalar(select(SyncOutbox))
                        self.assertEqual(batch.status, status)
                        self.assertEqual(row.batch_id, status)
                        self.assertEqual(row.status, "failed")
                finally:
                    store.close()

    def test_requeue_failed_batches_releases_events_for_matching_error(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            store = Store(root / "crawler.sqlite", root / "data")
            try:
                store.add_source(self._source())
                self._insert_oversized_batch(store, "local-failure", count=50)
                self._insert_oversized_batch(
                    store, "server-rejected", count=2, url_prefix="https://example.edu/notice/"
                )
                with store.database.session_factory.begin() as session:
                    # The helper links every outbox row to the newest batch;
                    # restore each batch's own members by canonical URL prefix.
                    first_keys = set()
                    for row in session.scalars(select(SyncOutbox)).all():
                        if '"canonicalUrl":"https://example.edu/news/' in row.payload_json:
                            row.batch_id = "local-failure"
                            first_keys.add(row.event_id)
                    self.assertEqual(len(first_keys), 50)
                    for item in session.scalars(
                        select(SyncBatchItem).where(SyncBatchItem.batch_id == "server-rejected")
                    ):
                        if item.item_key in first_keys:
                            session.delete(item)
                    session.get(SyncBatch, "local-failure").last_error = "immutable_object_changed"
                    rejected = session.get(SyncBatch, "server-rejected")
                    rejected.last_error = "server_rejected"
                    rejected.status = "failed"

                outbox = IngestionOutbox(store.database)
                result = outbox.requeue_failed_batches(errors={"immutable_object_changed"})
                self.assertEqual(result, {"batches": 1, "events": 50, "skipped": 0})

                with store.database.session_factory() as session:
                    batch = session.get(SyncBatch, "local-failure")
                    self.assertEqual(batch.status, "superseded")
                    self.assertEqual(
                        batch.last_error, "requeued_failed_batch:immutable_object_changed"
                    )
                    rejected_batch = session.get(SyncBatch, "server-rejected")
                    self.assertEqual(rejected_batch.status, "failed")
                    self.assertEqual(rejected_batch.last_error, "server_rejected")
                    rows = session.scalars(select(SyncOutbox)).all()
                    requeued = [row for row in rows if row.status == "pending"]
                    still_failed = [row for row in rows if row.status == "failed"]
                    self.assertEqual(len(requeued), 50)
                    self.assertEqual(len(still_failed), 2)
                    self.assertTrue(all(row.batch_id is None for row in requeued))
                    self.assertTrue(all(row.last_error is None for row in requeued))
                    self.assertTrue(all(row.response_json is None for row in requeued))
                    self.assertTrue(all(row.batch_id == "server-rejected" for row in still_failed))

                rebuilt = outbox.build_batch(
                    run_id="new-run",
                    batch_id="replacement",
                    producer_version="new-producer",
                    observed_at="2026-08-20T00:00:00+08:00",
                    limit=50,
                )
                self.assertIsNotNone(rebuilt)
                self.assertEqual(len(rebuilt.items), 50)
            finally:
                store.close()

    def test_requeue_failed_batches_refuses_mixed_membership(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            store = Store(root / "crawler.sqlite", root / "data")
            try:
                store.add_source(self._source())
                self._insert_oversized_batch(store, "mismatch", count=50)
                with store.database.session_factory.begin() as session:
                    batch = session.get(SyncBatch, "mismatch")
                    batch.last_error = "immutable_object_changed"
                    session.scalars(
                        select(SyncBatchItem).where(SyncBatchItem.batch_id == "mismatch")
                    ).first().status = "acked"
                outbox = IngestionOutbox(store.database)
                with self.assertRaisesRegex(ValueError, "completed or rejected items"):
                    outbox.requeue_failed_batches(errors={"immutable_object_changed"})
                with store.database.session_factory() as session:
                    batch = session.get(SyncBatch, "mismatch")
                    self.assertEqual(batch.status, "failed")
            finally:
                store.close()

    def test_requeue_failed_batches_retires_already_redelivered_batches(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            store = Store(root / "crawler.sqlite", root / "data")
            try:
                store.add_source(self._source())
                self._insert_oversized_batch(store, "stale", count=2)
                source = store.source_descriptor("source")
                with store.database.session_factory.begin() as session:
                    # An earlier recovery already moved both events into a
                    # newer batch that has since been acked; only the stale
                    # batch's item rows still reference them.
                    session.add(
                        SyncBatch(
                            id="newer",
                            run_id=None,
                            client_run_id="new-run",
                            sources_json=json.dumps(
                                [source.model_dump(by_alias=True, mode="json")],
                                ensure_ascii=False,
                                sort_keys=True,
                            ),
                            observed_at="2026-08-21T00:00:00+08:00",
                            payload_sha256="b" * 64,
                            protocol_version="1",
                            producer_version="new-producer",
                            status="acked",
                            attempts=1,
                            created_at="2026-08-21T00:00:00+08:00",
                            updated_at="2026-08-21T00:00:00+08:00",
                        )
                    )
                    for row in session.scalars(select(SyncOutbox)).all():
                        row.batch_id = "newer"
                        row.status = "acked"
                    stale = session.get(SyncBatch, "stale")
                    stale.last_error = "batch_rebuild_error"

                outbox = IngestionOutbox(store.database)
                result = outbox.requeue_failed_batches(errors={"batch_rebuild_error"})
                self.assertEqual(result, {"batches": 0, "events": 0, "skipped": 1})
                with store.database.session_factory() as session:
                    batch = session.get(SyncBatch, "stale")
                    self.assertEqual(batch.status, "superseded")
                    self.assertEqual(batch.last_error, "batch_rebuild_error")
                    rows = session.scalars(select(SyncOutbox)).all()
                    self.assertEqual({row.status for row in rows}, {"acked"})
                    self.assertEqual({row.batch_id for row in rows}, {"newer"})
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
