import unittest
from pathlib import Path

from ustc_crawler.adapters.jhtml import JhtmlAdapter


class JhtmlAdapterTests(unittest.TestCase):
    def test_keeps_only_article_appendices_as_plain_links(self) -> None:
        html = """
        <div class="News-detail-con"><p class="News-detail-title">报名通知</p>
        <div class="news-detail-news-con"><p>正文</p><a href="/a.pdf">原文</a></div>
        <div class="appendices"><p>附件下载</p><div class="appendices-fl">
            <a href="/a.pdf">重复文件</a>
            <a href="/u/cms/xjjs/form.docx" onclick="track()">
              <span class="appendices-span">&gt;附件1：报名表.docx</span></a>
            <a href="http://iat.ustc.edu.cn/u/cms/xjjs/form.docx">另一个入口</a>
            <a href="/calendar.xlsx"><span>&gt;日程.xlsx</span></a>
            <a href="https://other.example/out.pdf">站外下载</a>
            <a href="https://user@iat.ustc.edu.cn/private.pdf">身份信息</a>
            <a href="javascript:void(0)">脚本</a><a href="/home">首页</a>
            <a hidden href="/other.pdf">隐藏</a>
            <a href="/hidden.pdf"><span aria-hidden="true">隐藏标签</span></a>
        </div></div>
        <div class="appendices" style="display: none">
            <div class="appendices-fl"><a href="/draft.pdf">未发布</a></div>
        </div></div>
        <div class="appendices"><div class="appendices-fl">
            <a href="/footer.pdf">页脚</a></div></div>"""
        fields = JhtmlAdapter().extract("https://iat.ustc.edu.cn/x195/7868.jhtml", html)
        assert fields is not None
        self.assertEqual(
            fields.body_html,
            '<div class="news-detail-news-con"><p>正文</p><a href="/a.pdf">原文</a>'
            '<p><a href="https://iat.ustc.edu.cn/u/cms/xjjs/form.docx">附件1：报名表.docx</a></p>'
            '<p><a href="https://iat.ustc.edu.cn/calendar.xlsx">日程.xlsx</a></p></div>',
        )

    def test_iat_fixture(self) -> None:
        html = (Path(__file__).parent / "fixtures/adapters/jhtml/iat.html").read_text(
            encoding="utf-8"
        )
        fields = JhtmlAdapter().extract("https://iat.ustc.edu.cn/iat/xwdt/20230314/6731.html", html)
        self.assertIsNotNone(fields)
        self.assertIn("创客嘉年华", fields.title)
        self.assertEqual(fields.published_at, "2023-03-14")
        self.assertIn("科大讯飞", fields.body_html)

    def test_listing_page_returns_none(self) -> None:
        self.assertIsNone(
            JhtmlAdapter().extract(
                "https://iat.ustc.edu.cn/iat/xwdt/",
                "<html><body><p>列表</p></body></html>",
            )
        )

    def test_halfwidth_colon_date(self) -> None:
        html = (
            "<html><body><p class='News-detail-title'>标题</p>"
            "<div class='news-detail-notes'>发布时间: 2023-03-14 浏览次数: 10</div>"
            "<div class='news-detail-news-con'><p>正文内容</p></div>"
            "</body></html>"
        )
        fields = JhtmlAdapter().extract("https://iat.ustc.edu.cn/iat/xwdt/20230314/6731.html", html)
        self.assertIsNotNone(fields)
        self.assertEqual(fields.published_at, "2023-03-14")

    def test_single_digit_month_is_zero_padded(self) -> None:
        html = (
            "<html><body><p class='News-detail-title'>标题</p>"
            "<div class='news-detail-notes'>发布时间：2023-3-5 浏览次数：10</div>"
            "<div class='news-detail-news-con'><p>正文内容</p></div>"
            "</body></html>"
        )
        fields = JhtmlAdapter().extract("https://iat.ustc.edu.cn/iat/xwdt/20230305/6731.html", html)
        self.assertIsNotNone(fields)
        assert fields is not None
        self.assertEqual(fields.published_at, "2023-03-05")


if __name__ == "__main__":
    unittest.main()
