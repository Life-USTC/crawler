import unittest

from ustc_crawler.markdown import html_to_markdown

BASE = "https://careers.ustc.edu.cn/article/notice.htm"


class EmptyAttachmentLinkTests(unittest.TestCase):
    def test_labels_same_origin_ueditor_document_anchor(self) -> None:
        markdown = html_to_markdown(
            '<p><a class="ke-insertfile" href="/download/positions.xlsx"></a></p>',
            base_url=BASE,
        )

        self.assertEqual(
            markdown,
            "[附件](https://careers.ustc.edu.cn/download/positions.xlsx)",
        )

    def test_deduplicates_blank_targets(self) -> None:
        markdown = html_to_markdown(
            '<p><a class="ke-insertfile" href="/files/guide.pdf"></a>'
            '<a class="ke-insertfile" href="/files/guide.pdf"></a></p>',
            base_url=BASE,
        )

        self.assertEqual(
            markdown,
            "[附件](https://careers.ustc.edu.cn/files/guide.pdf)",
        )

    def test_keeps_distinct_empty_targets_in_one_attachment_block(self) -> None:
        markdown = html_to_markdown(
            '<p><a class="ke-insertfile" href="/files/first.xlsx"></a>'
            '<a class="ke-insertfile" href="/files/second.xlsx"></a></p>',
            base_url=BASE,
        )

        self.assertEqual(
            markdown,
            "[附件](https://careers.ustc.edu.cn/files/first.xlsx)"
            "[附件](https://careers.ustc.edu.cn/files/second.xlsx)",
        )

    def test_keeps_visible_competing_attachment_link_without_guessing(self) -> None:
        markdown = html_to_markdown(
            '<p><a class="ke-insertfile" href="/files/old-version.pdf"></a>'
            '<a class="ke-insertfile" href="/files/current-version.zip">附件下载</a></p>',
            base_url=BASE,
        )

        self.assertEqual(
            markdown,
            "[附件下载](https://careers.ustc.edu.cn/files/current-version.zip)",
        )

    def test_detects_direct_competitor_in_div_only_layout(self) -> None:
        markdown = html_to_markdown(
            '<div><a class="ke-insertfile" href="/files/old-copy.rar"></a>'
            '<a href="/files/current-copy.rar">附件下载</a></div>',
            base_url=BASE,
        )

        self.assertEqual(markdown, "[附件下载](https://careers.ustc.edu.cn/files/current-copy.rar)")

    def test_preserves_named_or_unmarked_anchors(self) -> None:
        markdown = html_to_markdown(
            '<p><a class="ke-insertfile" href="/files/named.pdf">上传说明</a>'
            '<a href="/files/unmarked.pdf"></a></p>',
            base_url=BASE,
        )

        self.assertEqual(
            markdown,
            "[上传说明](https://careers.ustc.edu.cn/files/named.pdf)",
        )

    def test_rejects_hidden_image_cross_origin_non_document_and_invalid_targets(self) -> None:
        markdown = html_to_markdown(
            '<div hidden><a class="ke-insertfile" href="/files/hidden.pdf"></a></div>'
            '<a class="ke-insertfile" href="/files/icon.pdf"><img src="/icon.gif"></a>'
            '<a class="ke-insertfile" href="https://other.example/files/external.pdf"></a>'
            '<a class="ke-insertfile" href="/watch?id=123"></a>'
            '<a class="ke-insertfile" href="http://[broken/files/x.pdf"></a>',
            base_url=BASE,
        )

        self.assertEqual(
            markdown,
            "[![](https://careers.ustc.edu.cn/icon.gif)]"
            "(https://careers.ustc.edu.cn/files/icon.pdf)",
        )

    def test_rejects_hidden_anchor_itself_and_important_hidden_styles(self) -> None:
        html = (
            '<a class="ke-insertfile" hidden href="/files/hidden.pdf"></a>'
            '<a class="ke-insertfile" aria-hidden="true" href="/files/aria.pdf"></a>'
            '<a class="ke-insertfile" style="display: none" href="/files/display.pdf"></a>'
            '<a class="ke-insertfile" style="visibility: hidden !important" '
            'href="/files/visibility.pdf"></a>'
            '<p style="display: none !important">'
            '<a class="ke-insertfile" href="/files/ancestor.pdf"></a></p>'
        )

        self.assertEqual(html_to_markdown(html, base_url=BASE), "")

    def test_does_not_label_direct_media(self) -> None:
        markdown = html_to_markdown(
            '<a class="ke-insertfile" href="/files/recording.mp4"></a>',
            base_url=BASE,
        )

        self.assertEqual(markdown, "")

    def test_rejects_credentialed_and_fragment_targets(self) -> None:
        markdown = html_to_markdown(
            '<a class="ke-insertfile" href="https://user@careers.ustc.edu.cn/a.pdf"></a>'
            '<a class="ke-insertfile" href="/files/a.pdf#page=2"></a>',
            base_url=BASE,
        )

        self.assertEqual(markdown, "")


if __name__ == "__main__":
    unittest.main()
