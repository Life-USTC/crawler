import unittest

from ustc_crawler.extract import _is_som_trs_css_summary, extract_page


class SomTrsSummaryTests(unittest.TestCase):
    def test_recognizes_only_complete_truncated_trs_css_shapes(self) -> None:
        valid = (
            "#TRS_AUTOADD_1343106519809 P { LINE-HEIGHT: 2; MARGIN-TOP...",
            "#TRS_AUTOADD_1422604105646 P { MARGIN-BOTTOM: 6px; FONT-S...",
            "#TRS_AUTOADD_1457940363765 P { FONT-SIZE: 10.5pt; MARGIN...",
            "#TRS_AUTOADD_1294195287278 { LINE-HEIGHT: 1.5; MARGIN-TOP...",
        )
        invalid = (
            "#TRS_AUTOADD_134310651980 P { LINE-HEIGHT: 2; MARGIN-TOP...",
            "#TRS_AUTOADD_1343106519809 { LINE-HEIGHT: 2; MARGIN-TOP...",
            "#TRS_AUTOADD_1294195287278 { LINE-HEIGHT: 2; MARGIN-TOP...",
            "#TRS_AUTOADD_1343106519809 P { LINE-HEIGHT: 2; MARGIN-TOP",
            "#TRS_AUTOADD_1343106519809 P { LINE-HEIGHT: 2; MARGIN-TOP... 详情",
            "#TRS_AUTOADD_1343106519809 P { LINE-HEIGHT: 2; MARGIN-TOP... 本周活动报名",
            "#TRS_AUTOADD_1294195287278 { LINE-HEIGHT: 1.5; MARGIN-TOP... 活动报名",
            "本周活动安排与报名方式见正文。",
        )
        for value in valid:
            with self.subTest(value=value):
                self.assertTrue(_is_som_trs_css_summary(value))
        for value in invalid:
            with self.subTest(value=value):
                self.assertFalse(_is_som_trs_css_summary(value))

    def test_clears_css_only_summary_without_changing_article_content(self) -> None:
        css = "#TRS_AUTOADD_1343106519809 P { LINE-HEIGHT: 2; MARGIN-TOP..."
        html = f"""
        <html><head><meta name="description" content="{css}"></head><body>
        <h1>活动预告</h1><div class="wp_articlecontent">
        <p>管理学院将于下周举办专题讲座。</p>
        <p><img src="/images/poster.png" alt="专题讲座海报"></p>
        </div></body></html>
        """
        page = extract_page(
            "https://som.ustc.edu.cn/2026/1223/c12a34/page.htm",
            html,
            source_id="unit-som-ustc-edu-cn",
        )

        self.assertIsNotNone(page.article)
        assert page.article is not None
        self.assertEqual(page.article.summary, "")
        self.assertEqual(page.article.body_text, "管理学院将于下周举办专题讲座。")
        self.assertIn("/images/poster.png", page.article.body_html)
        self.assertIn("管理学院将于下周举办专题讲座。", page.article.body_markdown)
        self.assertIn("专题讲座海报", page.article.body_markdown)
        self.assertEqual(
            [image.url for image in page.article.images],
            ["https://som.ustc.edu.cn/images/poster.png"],
        )

    def test_uses_only_a_body_supported_alternate_summary(self) -> None:
        css = "#TRS_AUTOADD_1343106519809 P { LINE-HEIGHT: 2; MARGIN-TOP..."
        html = f"""
        <html><head><meta name="description" content="{css}">
        <meta property="og:description" content="讲座将于周五举行，地点见海报。"></head><body>
        <h1>专题讲座</h1><div class="wp_articlecontent">
        <p>讲座将于周五举行，地点见海报。</p><p>欢迎师生参加。</p>
        </div></body></html>
        """
        page = extract_page(
            "https://som.ustc.edu.cn/2026/1223/c12a34/page.htm",
            html,
            source_id="unit-som-ustc-edu-cn",
        )

        self.assertIsNotNone(page.article)
        assert page.article is not None
        self.assertEqual(page.article.summary, "讲座将于周五举行，地点见海报。")
        self.assertIn("欢迎师生参加。", page.article.body_text)

    def test_clears_the_verified_no_paragraph_selector_variant(self) -> None:
        css = "#TRS_AUTOADD_1294195287278 { LINE-HEIGHT: 1.5; MARGIN-TOP..."
        html = f"""
        <html><head><meta name="description" content="{css}"></head><body>
        <h1>专题讲座</h1><div class="wp_articlecontent">
        <p>讲座将于周五举行，地点见海报。</p>
        </div></body></html>
        """
        page = extract_page(
            "https://som.ustc.edu.cn/2026/1223/c12a34/page.htm",
            html,
            source_id="unit-som-ustc-edu-cn",
        )

        self.assertIsNotNone(page.article)
        assert page.article is not None
        self.assertEqual(page.article.summary, "")
        self.assertEqual(page.article.body_text, "讲座将于周五举行，地点见海报。")

    def test_keeps_mixed_or_other_source_descriptions(self) -> None:
        css = "#TRS_AUTOADD_1343106519809 P { LINE-HEIGHT: 2; MARGIN-TOP..."
        for source_id, description in (
            ("unit-som-ustc-edu-cn", css + " 本周讲座报名中"),
            ("news", css),
        ):
            with self.subTest(source_id=source_id):
                html = f"""
                <html><head><meta name="description" content="{description}"></head><body>
                <h1>专题讲座</h1><div class="wp_articlecontent">
                <p>讲座将于周五举行，地点见海报。</p></div></body></html>
                """
                page = extract_page(
                    "https://som.ustc.edu.cn/2026/1223/c12a34/page.htm",
                    html,
                    source_id=source_id,
                )
                self.assertIsNotNone(page.article)
                assert page.article is not None
                self.assertEqual(page.article.summary, description)


if __name__ == "__main__":
    unittest.main()
