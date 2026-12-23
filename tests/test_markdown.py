import unittest
from unittest.mock import patch

from bs4 import BeautifulSoup
from markdown_it import MarkdownIt

from ustc_crawler.markdown import (
    _join_repeated_table_italics,
    _strip_paragraph_layout_whitespace,
    html_to_markdown,
    image_source_hash,
    image_source_urls,
    local_image_url,
)


class HtmlToMarkdownTests(unittest.TestCase):
    def test_matching_chsi_migrated_image_source_is_registered_and_rendered(self) -> None:
        base = "https://som.ustc.edu.cn/news/2020/0607/article.htm"
        stale = "W020100607391200473258.do?method=downFile&id=24711522"
        source = "https://yz.chsi.com.cn/news/file.do?id=24711522&method=downFile"
        html = (
            '<p><img src="' + stale + '" oldsrc="' + stale + '" '
            '_fcksavedurl="http://yz.chsi.com.cn/news/file.do?method=downFile&amp;id=24711522" '
            'alt="" title=""></p>'
        )

        self.assertEqual(image_source_urls(html, base_url=base), (source,))
        self.assertEqual(
            html_to_markdown(
                html,
                base_url=base,
                image_sources={image_source_hash(source): source},
                strict_image_sources=True,
            ),
            f"![]({local_image_url(source)})",
        )

    def test_chsi_migrated_image_source_requires_exact_matching_ids_and_target(self) -> None:
        base = "https://som.ustc.edu.cn/news/2020/0607/article.htm"
        stale = "W020100607391200473258.do?method=downFile&id=24711522"
        saved = "http://yz.chsi.com.cn/news/file.do?method=downFile&amp;id=24711522"
        expected = f"{base.rsplit('/', 1)[0]}/W020100607391200473258.do?id=24711522&method=downFile"
        variants = (
            saved.replace("24711522", "24711523"),
            saved.replace("yz.chsi.com.cn", "chsi.com.cn"),
            saved + "&download=1",
            saved + "#image",
            saved.replace("http://", "http://user@"),
            "http://yz.chsi.com.cn:80/news/file.do?method=downFile&amp;id=24711522",
        )
        for target in variants:
            html = f'<p><img src="{stale}" oldsrc="{stale}" _fcksavedurl="{target}"></p>'
            with self.subTest(target=target):
                self.assertEqual(image_source_urls(html, base_url=base), (expected,))

        mismatched_oldsrc = (
            f'<p><img src="{stale}" oldsrc="{stale.replace("24711522", "24711523")}" '
            f'_fcksavedurl="{saved}"></p>'
        )
        self.assertEqual(image_source_urls(mismatched_oldsrc, base_url=base), (expected,))

    def test_join_bold_fragments_without_inventing_spaces_or_consuming_literal_stars(self) -> None:
        md = html_to_markdown(
            "<p><b>2026</b><strong>03</strong> · <b>Post</b><strong>doctoral</strong> · "
            "<b><span>报告已发布。</span></b><strong>报名说明</strong> · "
            "<b>王志刚 </b><strong>理学博士</strong> · <b>甲</b>&nbsp;<strong>乙</strong> · "
            "<b>编号AB123****456CD</b></p>"
        )
        self.assertEqual(
            md,
            "**202603** · **Postdoctoral** · **报告已发布。报名说明** · "
            "**王志刚 理学博士** · **甲\xa0乙** · **编号AB123\\*\\*\\*\\*456CD**",
        )

    def test_join_editor_wrapped_bold_numbered_and_dated_labels(self) -> None:
        for parts in [
            ("1.", "报名方式"),
            ("2", "）现场说明"),
            ("2026", "年度公告"),
            ("3", "、报名时间：", "5-7.5", "天"),
        ]:
            with self.subTest(parts=parts):
                text = "".join(
                    '<span style="font-family: serif"><strong>'
                    f'<span lang="zh" style="color: black">{part}</span></strong></span>'
                    for part in parts
                )
                md = html_to_markdown(f"<p>{text}</p>")
                rendered = BeautifulSoup(MarkdownIt().render(md), "html.parser")
                self.assertEqual(rendered.p.get_text(), "".join(parts))
                self.assertEqual(
                    [node.get_text() for node in rendered.p.find_all("strong")], ["".join(parts)]
                )

    def test_keep_bold_editor_table_labels_separate_at_a_slash(self) -> None:
        md = html_to_markdown(
            "<table><tr><td><p><span><strong>线上</strong></span>"
            "<span><strong>/</strong></span><span><strong>线下</strong></span></p></td>"
            "<td><strong>类别</strong></td></tr><tr><td>甲</td><td>乙</td></tr></table>"
        )
        cell = BeautifulSoup(MarkdownIt().enable("table").render(md), "html.parser").select_one(
            "tbody td"
        )
        self.assertEqual(cell.get_text(), "线上/线下")
        self.assertEqual([node.get_text() for node in cell.find_all("strong")], ["线上", "线下"])
        self.assertIn("**线上**/**线下**", md)

    def test_join_adjacent_editor_italics_in_rowspanned_table_cells(self) -> None:
        fragments = "".join(
            f'<em><span style="font-style: italic">段{i}</span></em>' for i in range(1, 8)
        )
        fragments += '<em><span style="font-style: italic"><span>末段</span><br></span></em>'
        md = html_to_markdown(
            '<table><tr><td rowspan="2"><p>前文 '
            + fragments
            + ' <a href="https://example.invalid/source">出处</a></p></td><td>首行</td></tr>'
            "<tr><td>次行</td></tr></table>"
        )
        table = BeautifulSoup(MarkdownIt().enable("table").render(md), "html.parser").table
        self.assertEqual(len(table.select("tbody tr")), 2)
        first_cell = table.select_one("tbody td")
        self.assertEqual(
            [node.get_text() for node in first_cell.find_all("em")],
            ["段1段2段3段4段5段6段7末段"],
        )
        self.assertEqual(first_cell.find("a")["href"], "https://example.invalid/source")
        self.assertEqual(first_cell.get_text(), "前文 段1段2段3段4段5段6段7末段 出处")

    def test_two_editor_italics_require_a_rowspanned_cell_and_safe_siblings(self) -> None:
        pair = (
            '<em><span style="font-style: italic">甲</span></em>'
            '<em><span style="font-style: italic">乙</span></em>'
        )
        positive = BeautifulSoup(
            f'<table><tr><td rowspan="2"><p>{pair}</p></td></tr></table>', "html.parser"
        )
        _join_repeated_table_italics(positive)
        self.assertEqual(len(positive.find("td").find_all("em")), 1)
        self.assertEqual(positive.find("em").get_text(), "甲乙")

        for html in (
            f"<table><tr><td><p>{pair}</p></td></tr></table>",
            f'<table><tr><td rowspan="2"><p><a href="/x">{pair}</a></p></td></tr></table>',
            f'<table><tr><td rowspan="2"><p><code>{pair}</code></p></td></tr></table>',
            f'<table><tr><td rowspan="2"><table><tr><td><p>{pair}</p></td></tr></table></td></tr></table>',
        ):
            with self.subTest(html=html):
                soup = BeautifulSoup(html, "html.parser")
                _join_repeated_table_italics(soup)
                self.assertEqual(len(soup.find_all("em")), 2)

    def test_leave_ambiguous_or_non_rowspanned_editor_italics_alone(self) -> None:
        runs = "".join(f"<em><span>段{i}</span></em>" for i in range(8))
        cases = (
            f"<table><tr><td>{runs}</td><td>邻格</td></tr></table>",
            '<table><tr><td rowspan="2"><em><span>段0</span></em>'
            "<em><span><strong>段1</strong></span></em>"
            + "".join(f"<em><span>段{i}</span></em>" for i in range(2, 8))
            + "</td><td>甲</td></tr><tr><td>乙</td></tr></table>",
            '<table><tr><td rowspan="2"><em><span class="editor">段0</span></em>'
            '<em><span class="editor">段1</span></em>'
            + "".join(f"<em><span>段{i}</span></em>" for i in range(2, 8))
            + "</td><td>甲</td></tr><tr><td>乙</td></tr></table>",
            '<table><tr><td rowspan="2"><em><span style="display:none">隐藏</span></em>'
            "<em><span>段1</span></em>"
            + "".join(f"<em><span>段{i}</span></em>" for i in range(2, 8))
            + "</td><td>甲</td></tr><tr><td>乙</td></tr></table>",
            '<table><tr><td rowspan="2"><em><span>段0*</span></em>'
            "<em><span>段1</span></em>"
            + "".join(f"<em><span>段{i}</span></em>" for i in range(2, 8))
            + "</td><td>甲</td></tr><tr><td>乙</td></tr></table>",
            '<table><tr><td rowspan="2"><em><span>段0<br>续</span></em>'
            "<em><span>段1</span></em>"
            + "".join(f"<em><span>段{i}</span></em>" for i in range(2, 8))
            + "</td><td>甲</td></tr><tr><td>乙</td></tr></table>",
            '<table><tr><td rowspan="2"><em><span>段0<br></span></em>'
            "<em><span>段1</span></em>"
            + "".join(f"<em><span>段{i}</span></em>" for i in range(2, 8))
            + "</td><td>甲</td></tr><tr><td>乙</td></tr></table>",
            '<table><tr><td rowspan="2"><em><span>段0</span></em>'
            '<em><span><a href="https://example.invalid">段1</a></span></em>'
            + "".join(f"<em><span>段{i}</span></em>" for i in range(2, 8))
            + "</td><td>甲</td></tr><tr><td>乙</td></tr></table>",
        )
        for html in cases:
            with self.subTest(html=html):
                soup = BeautifulSoup(html, "html.parser")
                before = len(soup.find("td").find_all("em"))
                _join_repeated_table_italics(soup)
                self.assertEqual(len(soup.find("td").find_all("em")), before)

    def test_do_not_join_editor_italics_outside_tables(self) -> None:
        md = html_to_markdown(
            '<p><em><span style="font-style: italic">一个</span></em>'
            '<em><span style="font-style: italic">两个</span></em></p>'
        )
        self.assertEqual(md, "*一个**两个*")

    def test_keep_authored_boundaries_in_other_editor_bold_runs(self) -> None:
        lead = "<span><strong>1.</strong></span>"
        body = "<span><strong>报名方式</strong></span>"
        cases = (
            f"<p>前言{lead}{body}</p>",
            f"<p>{lead}　{body}</p>",
            f"<p>{lead}<br>{body}</p>",
            f"<p>{lead}<span><strong>报名***方式</strong></span></p>",
            f'<p>{lead}<span><strong><a href="/detail">报名方式</a></strong></span></p>',
            f"<p>{lead}<span><strong><em>报名方式</em></strong></span></p>",
            f"<p>{lead}<span><strong><code>报名方式</code></strong></span></p>",
            f'<p>{lead}<span style="font-weight: normal"><strong>报名方式</strong></span></p>',
            f'<p>{lead}<span style="visibility: hidden"><strong>报名方式</strong></span></p>',
            f'<p>{lead}<span data-latex="x"><strong>报名方式</strong></span></p>',
            f"<p>{lead}<span><strong>报名方式 https://example.org/</strong></span></p>",
            f"<p><span><strong>申请资料</strong></span>{body}</p>",
            "<p><span><strong>报名资料（</strong></span><span><strong>2026</strong></span>"
            "<span><strong>年度）</strong></span></p>",
            "<p><span><strong>1234</strong></span><span><strong>5678</strong></span></p>",
            f"<table><tr><td><p>{lead}{body}</p></td><td>说明</td></tr></table>",
        )
        for html in cases:
            with self.subTest(html=html):
                with patch("ustc_crawler.markdown._join_editor_bold_spans"):
                    before = html_to_markdown(html, base_url="https://example.org/")
                self.assertEqual(html_to_markdown(html, base_url="https://example.org/"), before)

    def test_leave_bare_link_blocks_code_line_breaks_and_different_styles_alone(self) -> None:
        md = html_to_markdown(
            "<p>https://example.org/guide<b>，</b><strong>说明</strong></p>"
            "<p>help@example.org<b>：</b><strong>教务办</strong></p>"
            "<p><b>甲</b><br><strong>乙</strong></p>"
            "<pre><code><b>甲</b><b>乙</b></code></pre>"
            '<p><b style="color:red">新</b><strong style="color:blue">旧</strong></p>'
        )
        self.assertEqual(
            md,
            "https://example.org/guide**，****说明**\n\n"
            "help@example.org**：****教务办**\n\n"
            "**甲**\n**乙**\n\n```\n甲乙\n```\n\n**新****旧**",
        )

    def test_keep_link_boundaries_and_registered_image_urls(self) -> None:
        base = "https://example.org/"
        photo = base + "photo.jpg"
        md = html_to_markdown(
            '<a href="/doc.pdf" title="文件"><b>报名</b><strong>表</strong></a> · '
            '<b><a href="/a">甲</a></b><strong><a href="/b">乙</a></strong> · '
            '<a href="/album"><img src="/photo.jpg" alt="布告"></a>',
            base_url=base,
            image_sources={image_source_hash(photo): photo},
            strict_image_sources=True,
        )
        self.assertEqual(
            md,
            '[**报名表**](https://example.org/doc.pdf "文件") · '
            "**[甲](https://example.org/a)****[乙](https://example.org/b)** · "
            f"[![布告]({local_image_url(photo)})](https://example.org/album)",
        )

    def test_keep_ambiguous_headerless_first_rows_and_other_table_cells(self) -> None:
        md = html_to_markdown(
            "<table><tr><td><b>批次：</b><strong>03</strong></td><td><b>状态</b></td></tr>"
            "<tr><td><b>20</b><strong>26</strong></td><td>完成</td></tr></table>"
            "<table><tr><th>姓名</th><th>状态</th></tr>"
            "<tr><td><b>成员</b><strong>（研究生）</strong></td><td>完成</td></tr></table>"
        )
        self.assertEqual(
            md,
            "|  |  |\n| --- | --- |\n| **批次：****03** | **状态** |\n| **2026** | 完成 |\n\n"
            "| 姓名 | 状态 |\n| --- | --- |\n| **成员（研究生）** | 完成 |",
        )

    def test_isolated_td_wrapped_data_tables_keep_rows_cells_and_boundaries(self) -> None:
        md = html_to_markdown(
            '<div><td align="center"><div><p>前言</p>'
            "<table><tr><td>A1</td><td>A2</td></tr>"
            "<tr><td>A3</td><td>A4</td></tr></table>"
            "<p>中间</p>"
            "<table><tr><td>B1</td><td>B2</td></tr>"
            "<tr><td>B3</td><td>B4</td></tr></table><p>后言</p>"
            "</div></td></div>"
        )
        self.assertEqual(
            md,
            "前言\n\n|  |  |\n| --- | --- |\n| A1 | A2 |\n| A3 | A4 |\n\n"
            "中间\n\n|  |  |\n| --- | --- |\n| B1 | B2 |\n| B3 | B4 |\n\n后言",
        )

    def test_anonymous_definition_wrapped_data_tables_render_in_source_order(self) -> None:
        table = (
            "<table><colgroup><col><col></colgroup>"
            "<tr><td>项目</td><td>状态</td></tr>"
            '<tr><td>申请</td><td><a href="/detail">详情</a></td></tr></table>'
        )
        for wrapper in ("<dl><dd>{}</dd></dl>", "<dl><dl><dl><dd>{}</dd></dl></dl></dl>"):
            with self.subTest(wrapper=wrapper):
                md = html_to_markdown(
                    f"<p>前言</p>{wrapper.format(table)}<p>后言</p>",
                    base_url="https://example.org/",
                )
                rendered = BeautifulSoup(MarkdownIt().enable("table").render(md), "html.parser")
                self.assertEqual(
                    [tag.name for tag in rendered.find_all(recursive=False)], ["p", "table", "p"]
                )
                self.assertEqual(
                    [
                        [cell.get_text() for cell in row.find_all("td")]
                        for row in rendered.select("tbody tr")
                    ],
                    [["项目", "状态"], ["申请", "详情"]],
                )
                self.assertEqual(
                    [link["href"] for link in rendered.select("table a")],
                    ["https://example.org/detail"],
                )
                self.assertNotIn(":   ", md)

    def test_numbered_data_headings_split_across_office_font_spans(self) -> None:
        table = (
            "<table><tr><td><strong>学科名称</strong></td><td><p>"
            '<span style="font-size:16px"><strong><span>考试科目</span></strong></span>'
            '<span style="font-family:Calibri"><strong><span>1</span></strong></span>'
            "</p></td></tr><tr><td>甲</td><td>基础课</td></tr></table>"
        )
        md = html_to_markdown(f"<dl><dd>{table}</dd></dl>")
        self.assertIn("**考试科目1**", md)
        self.assertNotIn("****", md)
        # Preserve real definitions and headings containing authored punctuation.
        self.assertIn("****", html_to_markdown(f"<dl><dt>科目</dt><dd>{table}</dd></dl>"))
        literal = table.replace(">1<", ">*1<")
        self.assertIn("*1", html_to_markdown(f"<dl><dd>{literal}</dd></dl>"))

    def test_definition_table_with_complete_spans_keeps_every_cell_in_gfm(self) -> None:
        html = (
            "<dl><dd><table><tbody>"
            '<tr><td rowspan="2">主项</td><td colspan="2">范围</td></tr>'
            "<tr><td>甲</td><td>乙</td></tr>"
            "<tr><td>其他</td><td>丙</td><td>丁</td></tr>"
            "</tbody></table></dd></dl>"
        )
        md = html_to_markdown(html)
        rendered = BeautifulSoup(MarkdownIt().enable("table").render(md), "html.parser")
        # GFM keeps colspan padding and pads the row under a rowspan on the
        # right. The reader uses the unchanged archive to restore alignment.
        self.assertEqual(
            [
                [cell.get_text() for cell in row.find_all("td")]
                for row in rendered.select("tbody tr")
            ],
            [["主项", "范围", ""], ["甲", "乙", ""], ["其他", "丙", "丁"]],
        )
        self.assertNotIn(":   ", md)
        self.assertNotIn("<table", md)

    def test_keep_merged_definition_tables_that_cannot_restore_their_grid(self) -> None:
        samples = {
            "rowspan overlap": (
                '<tr><td>甲</td><td rowspan="2">乙</td><td>丙</td></tr>'
                '<tr><td colspan="2">丁</td></tr>'
            ),
            "rowspan exceeds table": (
                '<tr><td rowspan="3">甲</td><td>乙</td></tr><tr><td>丙</td></tr>'
            ),
            "body wider than header": (
                '<tr><td colspan="2">甲</td></tr><tr><td colspan="3">乙</td></tr>'
            ),
            "invalid span": '<tr><td colspan="-2">甲</td><td>乙</td></tr><tr><td>丙</td><td>丁</td></tr>',
            "too many columns": '<tr><td colspan="129">甲</td></tr><tr><td colspan="129">乙</td></tr>',
            "authored spanning header": (
                '<thead><tr><th colspan="2">甲</th></tr></thead><tr><td>乙</td><td>丙</td></tr>'
            ),
            "linked merged cell": (
                '<tr><td colspan="2"><a href="/detail">甲</a></td></tr><tr><td>乙</td><td>丙</td></tr>'
            ),
        }
        for name, rows in samples.items():
            with self.subTest(name=name):
                md = html_to_markdown(f"<dl><dd><table>{rows}</table></dd></dl>")
                self.assertIn(":   ", md)
                self.assertIn("甲", md)

    def test_keep_authored_definitions_and_nonstandalone_tables(self) -> None:
        table = "<table><tr><td>甲</td><td>乙</td></tr><tr><td>丙</td><td>丁</td></tr></table>"
        samples = {
            "term": (f"<dl><dt>术语</dt><dd>{table}</dd></dl>", "术语"),
            "ancestor term": (
                f"<dl><dt>术语</dt><dd><dl><dd>{table}</dd></dl></dd></dl>",
                "术语",
            ),
            "wrapper attributes": (f'<dl><dd class="entry">{table}</dd></dl>', "丙"),
            "definition prose": (f"<dl><dd>说明{table}</dd></dl>", "说明"),
            "wrapper prose": (f"<dl>前言<dd>{table}</dd></dl>", "前言"),
            "merged row with gap": (
                '<dl><dd><table><tr><td colspan="3">表头</td></tr>'
                "<tr><td>甲</td><td>乙</td></tr></table></dd></dl>",
                "表头",
            ),
            "nested table": (
                f"<dl><dd><table><tr><td>{table}</td><td>邻格</td></tr></table></dd></dl>",
                "邻格",
            ),
            "uneven rows": (f"<dl><dd>{table.replace('<td>丁</td>', '')}</dd></dl>", "丙"),
        }
        for name, (html, text) in samples.items():
            with self.subTest(name=name):
                md = html_to_markdown(html)
                self.assertIn(":   ", md)
                self.assertIn(text, md)

    def test_keep_code_and_registered_image_table_behavior_in_definition_wrappers(self) -> None:
        rows = "<tr><td>{}</td><td>状态</td></tr><tr><td>甲</td><td>完成</td></tr>"
        wrapper = "<dl><dd><table>{}</table></dd></dl>"
        code = html_to_markdown(f"<pre><code>{wrapper.format(rows.format('示例'))}</code></pre>")
        self.assertEqual([token.type for token in MarkdownIt().parse(code)], ["fence"])
        self.assertIn(":   ", code)

        cell_code = html_to_markdown(wrapper.format(rows.format("<code>示例</code>")))
        self.assertIn(":   ", cell_code)
        self.assertIn("`示例`", cell_code)

        base = "https://example.org/"
        photo = base + "photo.jpg"
        image = wrapper.format(rows.format('<img src="/photo.jpg" alt="示意图">'))
        md = html_to_markdown(
            image,
            base_url=base,
            image_sources={image_source_hash(photo): photo},
            strict_image_sources=True,
        )
        rendered = BeautifulSoup(MarkdownIt().enable("table").render(md), "html.parser")
        self.assertEqual(
            [img["src"] for img in rendered.select("table img")], [local_image_url(photo)]
        )

    def test_strong_wrapped_single_row_table_keeps_emphasis_and_neighbor_boundary(self) -> None:
        md = html_to_markdown(
            '<b style="mso-bidi-font-weight: normal"><span><p><table><tr>'
            "<td>首格</td><td><strong>已有强调</strong>正文</td><td>第三格</td>"
            "</tr></table></p></span></b>"
            "<table><tr><th>姓名</th><th>状态</th></tr>"
            "<tr><td>甲</td><td>完成</td></tr></table>"
        )
        self.assertEqual(
            md,
            "| 首格 | 已有强调正文 | 第三格 |\n| --- | --- | --- |\n\n"
            "| 姓名 | 状态 |\n| --- | --- |\n| 甲 | 完成 |",
        )
        self.assertNotIn("****", md)
        self.assertEqual(
            sum(
                token.type == "th_open"
                for token in MarkdownIt("commonmark").enable("table").parse(md)
            ),
            5,
        )

    def test_strong_wrapped_multirow_table_keeps_bold_cells_and_neighbor_boundary(self) -> None:
        md = html_to_markdown(
            "<strong><table><tr><td>A</td><td>B</td><td>C</td><td>D</td></tr>"
            "<tr><td><strong>已有强调</strong>普通文字</td><td><p>第一段</p><p>第二段</p></td>"
            "<td>E</td><td>F</td></tr>"
            "<tr><td>G</td><td>H</td><td>I</td><td>J</td></tr></table></strong>"
            "<table><tr><th>N1</th><th>N2</th><th>N3</th><th>N4</th></tr>"
            "<tr><td>1</td><td>2</td><td>3</td><td>4</td></tr></table>"
        )
        self.assertEqual(
            md,
            "| A | B | C | D |\n| --- | --- | --- | --- |\n"
            "| **已有强调普通文字** | **第一段  第二段** | **E** | **F** |\n"
            "| **G** | **H** | **I** | **J** |\n\n"
            "| N1 | N2 | N3 | N4 |\n| --- | --- | --- | --- |\n"
            "| 1 | 2 | 3 | 4 |",
        )
        self.assertNotIn("****", md)

    def test_orphan_table_header_emphasis_does_not_leave_markdown_delimiters(self) -> None:
        md = html_to_markdown(
            "<div><td><div><table><tr>"
            "<td><strong>甲</strong><strong>：</strong></td><td><strong>乙</strong></td>"
            "</tr><tr><td>1</td><td>2</td></tr></table></div></td></div>"
        )
        self.assertEqual(
            md,
            "| 甲： | 乙 |\n| --- | --- |\n| 1 | 2 |",
        )
        self.assertNotIn("****", md)

    def test_leave_linked_image_tables_and_text_outside_strong_table_unchanged(self) -> None:
        base = "https://example.org/"
        photo = base + "photo.jpg"
        md = html_to_markdown(
            '<strong><table><tr><td><a href="/file.pdf">附件</a></td>'
            '<td><img src="/photo.jpg" alt="图片"></td></tr></table></strong>',
            base_url=base,
            image_sources={image_source_hash(photo): photo},
            strict_image_sources=True,
        )
        self.assertEqual(
            md,
            "**|  |  |\n| --- | --- |\n| [附件](https://example.org/file.pdf) | "
            f"![图片]({local_image_url(photo)}) |**",
        )

        md = html_to_markdown(
            "<strong>前文<table><tr><td>甲</td><td>乙</td></tr></table>后文</strong>"
        )
        self.assertEqual(
            md,
            "**前文\n\n|  |  |\n| --- | --- |\n| 甲 | 乙 |\n\n后文**",
        )

    def test_table_wrappers_preserve_irregular_rows_and_protected_contexts(self) -> None:
        table = "<table><tr><td>甲</td><td>乙</td></tr><tr><td>丙</td><td>丁</td>{}</tr></table>"
        wider = table.format("<td>戊</td>")
        regular = table.format("")
        merged = regular.replace("<td>丁", '<td colspan="2">丁')
        for grid in (wider, merged):
            for wrapper in ("<strong>{}</strong>", "<td>{}</td>"):
                with self.subTest(grid=grid, wrapper=wrapper):
                    md = html_to_markdown(wrapper.format(grid))
                    self.assertNotIn("| 甲 | 乙 |\n| --- |", md)
                    self.assertIn("丙 | 丁", md)
                    if grid == wider:
                        self.assertIn("戊", MarkdownIt("commonmark").enable("table").render(md))

        wrapped = f"<strong>{regular}</strong>"
        for context in (
            '<a href="https://example.org/">{}</a>',
            "<pre>{}</pre>",
            "<code>{}</code>",
        ):
            with self.subTest(context=context):
                md = html_to_markdown(context.format(wrapped), base_url="https://example.org/")
                self.assertIn("|  |  |\n| --- | --- |\n| 甲 | 乙 |\n| 丙 | 丁 |", md)

    def test_leave_empty_shells_nested_tables_and_existing_headers_untouched(self) -> None:
        parser = MarkdownIt("commonmark").enable("table")
        for html, expected_tables in (
            ("<div><td><div><table><tr></tr></table></div></td></div>", 0),
            (
                "<table><tr><td><strong><table><tr><td>A</td><td>B</td></tr>"
                "</table></strong></td></tr></table>",
                1,
            ),
            (
                "<strong><table><tr><th>姓名</th><th>状态</th></tr>"
                "<tr><td>甲</td><td>完成</td></tr></table></strong>",
                0,
            ),
        ):
            with self.subTest(html=html):
                markdown = html_to_markdown(html)
                self.assertEqual(
                    sum(token.type == "table_open" for token in parser.parse(markdown)),
                    expected_tables,
                )

    def test_preserve_reading_spaces_and_ambiguous_punctuation_boundaries(self) -> None:
        md = html_to_markdown(
            "<p><b>王志刚</b><strong>理学博士</strong> · "
            "<b>实验室</b><strong>Materials Lab</strong></p>"
            "<p><strong>1.</strong><b>&nbsp;&nbsp;填写申请表</b></p>"
            "<p><b>03</b><strong>截止：</strong>请阅读条款</p>"
            "<p><span><b>04</b><strong>截止：</strong></span><font>请阅读条款</font></p>"
            "<p><b>姓名</b><strong>：</strong>请阅读条款</p>"
            "<p><b>（</b><strong>1</strong><b>）开幕</b></p>"
            "<p><b>x</b><strong>xxx[0]</strong></p>"
        )
        self.assertEqual(
            md,
            "**王志刚****理学博士** · **实验室****Materials Lab**\n\n"
            "**1.\xa0\xa0填写申请表**\n\n"
            "**03****截止：**请阅读条款\n\n"
            "**04****截止：**请阅读条款\n\n"
            "**姓名****：**请阅读条款\n\n"
            "**（****1****）开幕**\n\n"
            "**x****xxx[0]**",
        )

    def test_keep_bold_runs_that_continue_across_editor_wrappers(self) -> None:
        md = html_to_markdown(
            "<p>预计在<strong>2026年</strong>"
            "<span><strong>1</strong><strong>月</strong><strong>18</strong><strong>日</strong></span>"
            "发布。</p>"
            "<p><b>3</b><b>月</b><span></span><font><span><strong>12日</strong></span></font>发布。</p>"
            "<p><b>时间：</b><st1:chsdate><b>2026</b><b>年</b><b>3</b><b>月</b></st1:chsdate></p>"
            "<p><strong>2026年</strong>：<span><b>1</b><b>月</b></span>启动。</p>"
        )
        self.assertEqual(
            md,
            "预计在**2026年****1****月****18****日**发布。\n\n"
            "**3****月****12日**发布。\n\n"
            "**时间：****2026****年****3****月**\n\n**2026年**：**1月**启动。",
        )

    def test_keep_bold_near_italic_or_literal_html_like_text(self) -> None:
        md = html_to_markdown(
            "<p><strong>1.</strong><b>Sample</b>, <i>Journal Title</i>.</p>"
            "<p><strong>附件</strong><b>&lt;&lt;目录&gt;&gt;</b></p>"
        )
        self.assertEqual(md, "**1.****Sample**, *Journal Title*.\n\n**附件****<<目录>>**")

    def test_nested_application_forms_retain_their_own_captions(self) -> None:
        base = "https://som.ustc.edu.cn/news/"
        html = (
            '<a href="/tech.doc">科创申请表.doc<img src="icon.gif">'
            '<a href="/other.doc" title="申请表">卓越申请表.doc</a></a>及附件'
        )
        icon = base + "icon.gif"
        md = html_to_markdown(html, base_url=base, image_sources={image_source_hash(icon): icon})
        self.assertEqual(
            md,
            "[科创申请表.doc](https://som.ustc.edu.cn/tech.doc) "
            f"![]({local_image_url(icon)})"
            '[卓越申请表.doc](https://som.ustc.edu.cn/other.doc "申请表")及附件',
        )

    def test_unlabelled_wrapper_does_not_replace_a_named_campus_download(self) -> None:
        md = html_to_markdown(
            '<a href="https://elsewhere.org/stale.pdf"><span>：'
            '<a href="/download.pdf">磋商文件.pdf</a></span></a>。'
            '<a href="/a.doc"><a href="/a.doc">同一附件</a></a>',
            base_url="https://dept.ustc.edu.cn/",
        )
        self.assertEqual(
            md,
            "：[磋商文件.pdf](https://dept.ustc.edu.cn/download.pdf)。"
            "[同一附件](https://dept.ustc.edu.cn/a.doc)",
        )

    def test_keep_distinct_nested_document_targets_without_borrowing_names(self) -> None:
        md = html_to_markdown(
            '<a href="/a.doc"><span><a href="/b.docx"><a href="/form.docx">'
            '申请表.docx</a></a></span></a>，并提交<a href="/a.doc">承诺书</a>',
            base_url="https://mba.ustc.edu.cn/",
        )
        self.assertEqual(
            md,
            "[申请表.docx](https://mba.ustc.edu.cn/form.docx)"
            "（另附[文件](https://mba.ustc.edu.cn/b.docx)），并提交"
            "[承诺书](https://mba.ustc.edu.cn/a.doc)",
        )

    def test_separate_nested_files_without_changing_ordinary_links_and_images(self) -> None:
        base = "https://campus.example/"
        md = html_to_markdown(
            '<a href="https://elsewhere.org/terms.pdf">章程.pdf'
            '<a href="/one.pdf">申请表.pdf<a href="/two.pdf">备案表.pdf</a></a></a>'
            '<a href="/details"><img src="/photo.jpg" alt="相册"></a>'
            '<a href="/register">报名</a>',
            base_url=base,
        )
        self.assertEqual(
            md,
            "[章程.pdf](https://elsewhere.org/terms.pdf) "
            "[申请表.pdf](https://campus.example/one.pdf) "
            "[备案表.pdf](https://campus.example/two.pdf)"
            "[![相册](https://campus.example/photo.jpg)](https://campus.example/details)"
            "[报名](https://campus.example/register)",
        )

    def test_empty_wrappers_do_not_invent_downloads_or_rename_a_linked_image(self) -> None:
        md = html_to_markdown(
            '<a href="outer.doc"><a href="inner.doc"></a></a>'
            '<a href="old.doc"><img src="cover.png" alt="原表"></a>'
            '<a href="old.doc"><a href="new.doc">新版.doc</a></a>',
            base_url="https://study.example/",
        )
        self.assertEqual(
            md,
            "[![原表](https://study.example/cover.png)](https://study.example/old.doc)"
            "[新版.doc](https://study.example/new.doc)",
        )

    def test_nested_editor_links_leave_plain_text_and_the_inner_destination_intact(self) -> None:
        md = html_to_markdown(
            '<a href="apply?id=1"><a href="apply?id=2">https://campus.example/apply?id=2</a></a>。'
            '<a href="mailto:help@example.org">咨询：'
            '<a href="mailto:help@example.org">教务办</a></a>'
            '<code>&lt;a href="one.doc"&gt;示例&lt;/a&gt;</code>',
            base_url="https://campus.example/",
        )
        self.assertEqual(
            md,
            "<https://campus.example/apply?id=2>。[咨询：教务办](mailto:help@example.org)"
            '`<a href="one.doc">示例</a>`',
        )

    def test_empty_report_titles_do_not_turn_following_prose_into_filenames(self) -> None:
        md = html_to_markdown(
            '两场报告《<a href="/first.ppt">》和《<a href="/second.ppt">》。'
            "报告结束后进行了讨论。</a></a>",
            base_url="https://campus.example/",
        )
        self.assertEqual(
            md,
            "两场报告《[文件](https://campus.example/first.ppt)》和"
            "《[文件](https://campus.example/second.ppt)》。报告结束后进行了讨论。",
        )

    def test_pasted_contact_sentences_do_not_leak_mailto_markup(self) -> None:
        md = html_to_markdown(
            '<a href="mailto:0123-4567/help@example.org%E3%80%82(office%EF%BC%89">'
            "help@example.org。(office）</a>，"
            '<a href="mailto:help@example.org?subject=Report%20(1)">其他问题</a>',
            base_url="https://campus.example/",
        )
        self.assertEqual(
            md,
            "help@example.org。(office），[其他问题](mailto:help@example.org?subject=Report%20(1))",
        )

    def test_migrated_download_does_not_reuse_the_editor_icons_old_target(self) -> None:
        base = "https://campus.example/"
        icon = base + "images/icon_pdf.gif"
        md = html_to_markdown(
            '<a href="/webpic/W010.pdf"><img src="/images/icon_pdf.gif"></a>'
            '<a href="/_upload/article/files/a.pdf">安装说明.pdf</a>、'
            '<a href="/webpic/W020.pdf"><img src="/images/icon_pdf.gif">'
            '<a href="/_upload/article/files/b.pdf">使用说明.pdf</a></a>。'
            '<a href="/webpic/W030.pdf">旧版指南.pdf</a>',
            base_url=base,
            image_sources={image_source_hash(icon): icon},
        )
        self.assertEqual(
            md,
            f"![]({local_image_url(icon)})[安装说明.pdf]({base}_upload/article/files/a.pdf)、"
            f"![]({local_image_url(icon)})[使用说明.pdf]({base}_upload/article/files/b.pdf)。"
            f"[旧版指南.pdf]({base}webpic/W030.pdf)",
        )

    def test_nested_links_inside_a_shared_style_do_not_lose_the_first_destination(self) -> None:
        md = html_to_markdown(
            '<a href="/policy"><font color="blue"><span>归档办法</span>，请填写《'
            '<a href="/form.doc"><font><span>登记簿</span>》，交接双方签字。</font></a>'
            "</font></a>",
            base_url="https://campus.example/",
        )
        self.assertEqual(
            md,
            "[归档办法](https://campus.example/policy)，请填写《"
            "[登记簿](https://campus.example/form.doc)》，交接双方签字。",
        )

    def test_keep_the_inline_format_of_captions_inside_a_wrapper(self) -> None:
        md = html_to_markdown(
            '<a href="/ref"><strong>上课地点<a href="/map">地图</a></strong></a>',
            base_url="https://campus.example/",
        )
        self.assertEqual(
            md, "**[上课地点](https://campus.example/ref) [地图](https://campus.example/map)**"
        )

    def test_preserve_a_real_image_or_a_different_file_beside_a_new_upload(self) -> None:
        md = html_to_markdown(
            '<a href="/webpic/map.pdf"><img src="/images/icon_pdf.gif" alt="地图"></a>'
            '<a href="/_upload/article/files/a.pdf">新通知</a>'
            '<a href="/webpic/rules.xls"><img src="/images/icon_xls.gif"></a>'
            '<a href="/_upload/article/files/b.pdf">报名表</a>',
            base_url="https://campus.example/",
        )
        self.assertIn("[![地图](https://campus.example/images/icon_pdf.gif)]", md)
        self.assertIn("](https://campus.example/webpic/rules.xls)", md)

    def test_multiple_pasted_copies_of_one_destination_make_one_link(self) -> None:
        md = html_to_markdown(
            '<a href="mailto:help@example.org"><a href="mailto:help@example.org"></a>'
            '<strong><a href="mailto:help@example.org">请联系</a></strong>教务办</a>',
            base_url="https://campus.example/",
        )
        self.assertEqual(md, "[**请联系**教务办](mailto:help@example.org)")

    def test_preserve_a_labelled_image_before_another_nested_download(self) -> None:
        md = html_to_markdown(
            '<a href="https://press.example/show.pdf"><img src="poster.png" alt="展览介绍">'
            '<a href="/map.pdf">地图</a></a>',
            base_url="https://campus.example/",
        )
        self.assertEqual(
            md,
            "[![展览介绍](https://campus.example/poster.png)](https://press.example/show.pdf) "
            "[地图](https://campus.example/map.pdf)",
        )

    def test_pasted_editor_switches_do_not_become_link_destinations(self) -> None:
        md = html_to_markdown(
            '<p><a href="https://example.org/paper.pdf&quot; /h">下载论文</a></p>'
            '<p><a href="https://example.org/news normalLink /tdkey a1 /tdfe -10 '
            '/tdfn https%3A/example.org/news /tdfu https:/example.org/news /tdlt inline">'
            "https://example.org/news</a></p>"
            '<p><a href="https://example.org/film/ &lt;br/&gt;">https://example.org/film/</a></p>',
            base_url="https://example.org/",
        )
        self.assertEqual(
            md.splitlines()[::2],
            [
                "[下载论文](https://example.org/paper.pdf)",
                "<https://example.org/news>",
                "<https://example.org/film/>",
            ],
        )

    def test_shared_video_and_doi_need_recognizable_boundaries(self) -> None:
        md = html_to_markdown(
            '<p><a href="https://example.org/press/: https:/doi.org/10.1234/abc.12">'
            "<span>doi.org/10.1234/abc.12</span></a></p>"
            '<p><a href="https://v.douyin.com/ab-CD1/ x@y.zz 02/28 abc:/">观看</a></p>'
            '<p><a href="/reports/Draft copy.pdf?q=open day">查看</a></p>',
            base_url="https://example.org/",
        )
        self.assertIn("[doi.org/10.1234/abc.12](https://doi.org/10.1234/abc.12)", md)
        self.assertIn("[观看](https://v.douyin.com/ab-CD1/)", md)
        self.assertIn("[查看](https://example.org/reports/Draft%20copy.pdf?q=open+day)", md)

    def test_ambiguous_pasted_addresses_keep_only_the_readable_label(self) -> None:
        for link in (
            "https://example.org/press/: https:/doi.org/10.1234/abc.12",
            "https://example.org/article normalLink /tdkey a1 /tdfu https:/other.org",
            "https://example.org/film/ &lt;br/&gt;",
            "https://twitter.com/example user?lang=en",
            "https://example.org/ https://other.org/",
        ):
            with self.subTest(link=link):
                md = html_to_markdown(
                    f'<p><a href="{link}">另见<strong>原文</strong></a></p>',
                    base_url="https://example.org/",
                )
                self.assertEqual(md.strip(), "另见**原文**")

    def test_spaces_in_link_paths_do_not_end_the_markdown_destination(self) -> None:
        md = html_to_markdown(
            '<p><a href="../docs/报告 2025%20(2).pdf" title="校内 公告">报告 2025</a></p>'
            '<p><a href="https://example.org/open day/">开放日</a></p>'
            '<p><a href="mailto:office@example.org">联系 我们</a></p>'
            "<code>https://example.org/open day/</code>",
            base_url="https://example.org/list/index.html",
        )
        self.assertIn('[报告 2025](https://example.org/docs/报告%202025%20(2).pdf "校内 公告")', md)
        self.assertIn("[开放日](https://example.org/open%20day/)", md)
        self.assertIn("[联系 我们](mailto:office@example.org)", md)
        self.assertIn("`https://example.org/open day/`", md)

    def test_attachment_labels_escape_only_unmatched_literal_brackets(self) -> None:
        base = "https://example.org/"
        md = html_to_markdown(
            '<a href="/_upload/article/files/rules.pdf">章程[补充]（修订]版）.pdf</a>'
            '<a href="/_upload/article/files/paired.pdf">章程[补充]</a>'
            '<a href="/_upload/article/files/escaped.pdf">已转义\\]标签.pdf</a>'
            '<a href="/_upload/article/files/open.pdf">表格[上版</a>'
            '<a href="/_upload/article/files/mixed.pdf">一]二[三]四[[五</a>'
            '<a href="/news">普通链接]文字</a>',
            base_url=base,
        )
        self.assertEqual(
            md,
            "[章程[补充]（修订\\]版）.pdf](https://example.org/_upload/article/files/rules.pdf)"
            "[章程[补充]](https://example.org/_upload/article/files/paired.pdf)"
            "[已转义\\]标签.pdf](https://example.org/_upload/article/files/escaped.pdf)"
            "[表格\\[上版](https://example.org/_upload/article/files/open.pdf)"
            "[一\\]二[三]四\\[\\[五](https://example.org/_upload/article/files/mixed.pdf)"
            "[普通链接]文字](https://example.org/news)",
        )

    def test_attachment_labels_with_code_or_images_are_unchanged(self) -> None:
        md = html_to_markdown(
            '<a href="/_upload/article/files/code.pdf">附件 <code>code]</code></a>'
            '<a href="/_upload/article/files/image.pdf"><img src="/cover.png" alt="图]注"></a>',
            base_url="https://example.org/",
        )
        self.assertEqual(
            md,
            "[附件 `code]`](https://example.org/_upload/article/files/code.pdf)"
            "[![图\\]注](https://example.org/cover.png)]"
            "(https://example.org/_upload/article/files/image.pdf)",
        )

    def test_broken_pdf_field_recovers_its_target_and_keeps_a_second_url(self) -> None:
        md = html_to_markdown(
            '<p>&lt;A href="https://campus.example/manual.pdf" '
            'oldsrc="manual.pdf" https://references.example/citation</p>',
            base_url="https://campus.example/",
        )
        self.assertIn("[附件（PDF）](https://campus.example/manual.pdf)", md)
        self.assertIn("https://references.example/citation", md)
        self.assertNotIn("oldsrc", md)

        incomplete = html_to_markdown(
            '<p>&lt;A href="https://campus.example/manual.pdf" oldsrc="manual.pdf"</p>',
            base_url="https://campus.example/",
        )
        self.assertIn("oldsrc", incomplete)

        titled = html_to_markdown(
            '<p>Download brief &lt;A href="https://campus.example/manual.pdf" '
            'oldsrc="manual.pdf" https://references.example/citation</p>',
            base_url="https://campus.example/",
        )
        self.assertIn("[Download brief](https://campus.example/manual.pdf)", titled)
        self.assertIn("https://references.example/citation", titled)

        with_reference = html_to_markdown(
            "<p>参见《管理办法》编号（科发人教字〔2004〕317号）（"
            '&lt;A href="https://campus.example/manual.pdf" '
            'oldsrc="manual.pdf" https://references.example/citation</p>',
            base_url="https://campus.example/",
        )
        self.assertIn(
            "参见[《管理办法》](https://campus.example/manual.pdf)"
            "编号（科发人教字〔2004〕317号）（",
            with_reference,
        )

    def test_broken_doc_field_links_the_following_bold_title(self) -> None:
        md = html_to_markdown(
            '<p>&lt;A href="https://campus.example/form.doc" target="_blank" '
            'oldsrc="form.doc" <strong>Application form</strong></p>',
            base_url="https://campus.example/",
        )
        self.assertIn("[**Application form**](https://campus.example/form.doc)", md)
        self.assertNotIn("oldsrc", md)

    def test_broken_document_fields_need_a_matching_filename_and_leave_code_alone(self) -> None:
        mismatch = html_to_markdown(
            '<p>&lt;A href="https://campus.example/other.doc" target="_blank" '
            'oldsrc="form.doc" <strong>Application form</strong></p>',
            base_url="https://campus.example/",
        )
        self.assertIn("oldsrc", mismatch)
        self.assertNotIn("[**Application form**](https://campus.example/other.doc)", mismatch)

        code = html_to_markdown(
            '<pre>&lt;A href="https://campus.example/form.doc" target="_blank" '
            'oldsrc="form.doc" <strong>example</strong></pre>',
            base_url="https://campus.example/",
        )
        self.assertIn("oldsrc", code)
        self.assertNotIn("[**example**](https://campus.example/form.doc)", code)

        for href in (
            "https://other.example/form.pdf",
            "mailto:form.pdf",
            "https://[::1/form.pdf",
        ):
            with self.subTest(href=href):
                unsafe = html_to_markdown(
                    f'<p>&lt;A href="{href}" oldsrc="form.pdf" '
                    "https://references.example/citation</p>",
                    base_url="https://campus.example/",
                )
                self.assertIn("oldsrc", unsafe)

    def test_ambiguous_or_nested_wcm_fields_do_not_create_links(self) -> None:
        field = '&lt;A href="/manual.pdf" oldsrc="manual.pdf"'
        reference = "https://references.example/citation"
        for fragment in (
            f'<a href="/existing">{field} {reference}</a>',
            f"{field} &gt; {reference}",
            f"{field} https://campus.example/manual.pdf",
            f"{field} ordinary text {reference}",
            f'{field} class="other" {reference}',
            '&lt;A href="/manual.pdf" oldsrc="https://other.example/manual.pdf" ' + reference,
        ):
            with self.subTest(fragment=fragment):
                md = html_to_markdown(f"<p>{fragment}</p>", base_url="https://campus.example/")
                self.assertNotIn("](https://campus.example/manual.pdf)", md)
                self.assertIn("oldsrc", md)

    def test_wcm_download_icon_retains_its_registered_gif_and_restores_its_label(self) -> None:
        base = "https://campus.example/notice"
        directory = "aa/bb/0123456789abcdef0123456789ab"
        icon = f"/_upload/article/images/{directory}/W020000000000000000001.gif"
        file = f"/_upload/article/files/{directory}/W020000000000000000002.pdf"
        html = (
            "<p>有关材料</p>"
            f'<p><img <a="" a="" border="0" href="{file}" needdownload="true" '
            f'oldsrc="{file}" src="{icon}" target="_blank" 课程说明.pdf<=""/></p>'
            "<p>后续说明</p>"
        )
        image_url = "https://campus.example" + icon
        self.assertEqual(image_source_urls(html, base_url=base), (image_url,))
        md = html_to_markdown(
            html,
            base_url=base,
            image_sources={image_source_hash(image_url): image_url},
            strict_image_sources=True,
        )
        self.assertEqual(
            md,
            f"有关材料\n\n![]({local_image_url(image_url)}) "
            f"[课程说明.pdf](https://campus.example{file})\n\n后续说明",
        )

    def test_wcm_download_icon_uses_the_verified_type_for_a_timestamp_label(self) -> None:
        base = "https://campus.example/notice"
        directory = "aa/bb/0123456789abcdef0123456789ab"
        icon = f"/_upload/article/images/{directory}/W020000000000000000001.gif"
        file = (
            f"https://campus.example/_upload/article/files/{directory}/W020000000000000000002.ppt"
        )
        html = (
            f'<p><img 20111221124400.ppt<="" <a="" a="" border="0" href="{file}" '
            f'needdownload="true" oldsrc="{file}" src="{icon}" target="_blank"/></p>'
        )
        self.assertEqual(
            html_to_markdown(html, base_url=base, image_sources={}, strict_image_sources=True),
            f"[附件.ppt]({file})",
        )

    def test_download_icon_only_restores_punctuation_from_a_matching_title(self) -> None:
        base = "https://campus.example/notice"
        directory = "aa/bb/0123456789abcdef0123456789ab"
        icon = f"/_upload/article/images/{directory}/W020000000000000000001.gif"
        file = f"/_upload/article/files/{directory}/W020000000000000000002.pdf"
        fragment = (
            f'<img <a="" a="" border="0" href="{file}" needdownload="true" '
            f'oldsrc="{file}" src="{icon}" target="_blank" 方法_理论_导读_.pdf<=""/>'
        )
        heading = "方法·理论“导读”"
        for first, name in [
            (f"<p>{heading}</p>", heading),
            ("<p>方法·理论“研究”</p>", "方法_理论_导读_"),
            (f"<p hidden>{heading}</p>", "方法_理论_导读_"),
            (f"<p><a href='/other'>{heading}</a></p>", "方法_理论_导读_"),
        ]:
            with self.subTest(first=first):
                md = html_to_markdown(
                    first + fragment, base_url=base, image_sources={}, strict_image_sources=True
                )
                escaped = name.replace("_", r"\_")
                self.assertIn(f"[{escaped}.pdf](https://campus.example{file})", md)

    def test_unverified_wcm_download_icons_do_not_create_links(self) -> None:
        base = "https://campus.example/notice"
        directory = "aa/bb/0123456789abcdef0123456789ab"
        icon = f"/_upload/article/images/{directory}/W020000000000000000001.gif"
        file = f"/_upload/article/files/{directory}/W020000000000000000002.doc"
        fragment = (
            f'<img <a="" a="" border="0" href="{file}" needdownload="true" '
            f'oldsrc="{file}" src="{icon}" target="_blank" 申请表.doc<=""/>'
        )
        for html in (
            fragment.replace(' <a=""', ""),
            fragment.replace(' a=""', ""),
            fragment.replace(' needdownload="true"', ""),
            fragment.replace(f'oldsrc="{file}"', f'oldsrc="{file.replace("002.doc", "003.doc")}"'),
            fragment.replace(file, "https://elsewhere.example" + file),
            fragment.replace(file, "https://campus.example@elsewhere.example" + file),
            fragment.replace(file, file + "?token=example"),
            fragment.replace(icon, icon.replace(".gif", ".jpg")),
            fragment.replace(icon, icon.replace("/aa/", "/cc/")),
            fragment.replace("申请表.doc", "申请表.pdf"),
            fragment.replace('申请表.doc<=""', '申请表.doc<="" 其他名称.doc<=""'),
            fragment.replace('申请表.doc<=""', '申请表.doc<="" onclick="show()"'),
            f'<a href="/existing">{fragment}</a>',
            f"<pre>{fragment}</pre>",
            f"<div hidden>{fragment}</div>",
        ):
            with self.subTest(html=html):
                md = html_to_markdown(html, base_url=base)
                self.assertNotRegex(md, r"\]\(https?://[^\s)]+/_upload/article/files/")

    def test_nested_citation_in_image_title_becomes_plain_text_with_url(self) -> None:
        source = "https://journal.example/articles/example"
        title = (
            "&lt;a href=&quot;"
            + source
            + "&quot;&gt;Nature reference &lt;span _fcksavedurl=&quot;"
            + source
            + "&quot; _fcksavedurl=&quot;"
            + source
            + "&quot; _fcksavedurl=&quot;"
            + source
            + "&quot;&gt;Nature article&lt;/span&gt;&lt;/a&gt;"
        )
        md = html_to_markdown(
            '<a href="https://gallery.example/photo.jpg" title="'
            + title
            + '"><img src="https://images.example/photo.jpg" alt="photo"></a>',
            base_url="https://campus.example/",
        )
        self.assertIn("[![photo](https://images.example/photo.jpg)]", md)
        self.assertIn("](https://gallery.example/photo.jpg", md)
        self.assertIn("Nature reference Nature article (" + source + ")", md)
        self.assertNotIn("_fcksavedurl", md)

        ordinary_link = html_to_markdown(
            '<a href="https://gallery.example/article" title="' + title + '">Article link</a>',
            base_url="https://campus.example/",
        )
        self.assertIn("_fcksavedurl", ordinary_link)

    def test_citation_title_cleanup_requires_all_saved_urls_to_match_its_link(self) -> None:
        source = "https://journal.example/articles/example"
        other = "https://journal.example/articles/other"
        title = (
            "&lt;a href=&quot;"
            + source
            + "&quot;&gt;Nature reference &lt;span _fcksavedurl=&quot;"
            + source
            + "&quot; _fcksavedurl=&quot;"
            + source
            + "&quot; _fcksavedurl=&quot;"
            + other
            + "&quot;&gt;Nature article&lt;/span&gt;&lt;/a&gt;"
        )
        md = html_to_markdown(
            '<a href="https://gallery.example/photo.jpg" title="'
            + title
            + '"><img src="https://images.example/photo.jpg" alt="photo"></a>',
            base_url="https://campus.example/",
        )
        self.assertIn("_fcksavedurl", md)
        self.assertIn("](https://gallery.example/photo.jpg", md)

    def test_table_image_needs_a_registered_source_and_keeps_literal_alt(self) -> None:
        url = "https://example.ustc.edu.cn/photo.jpg"
        local = local_image_url(url)
        cell = '<table><tr><td><img src="{}" alt="文本框:l"></td></tr></table>'
        self.assertNotIn(local, html_to_markdown(cell.format(local)))
        md = html_to_markdown(
            cell.format(url),
            base_url=url,
            image_sources={image_source_hash(url): url},
        )
        self.assertIn(rf"![文本框\:l]({local})", md)

    def test_webplus_photo_story_wraps_news_lines_and_caption(self) -> None:
        src = "https://dept.ustc.edu.cn/_upload/article/images/news.jpg"
        first = "在学校举行的研讨会上，老师和同学们围绕实验室的研究工作展开交流。"
        second = "参加活动的老师与同学分享设计思路，讨论了下一阶段的实验计划。"
        caption = "（图为师生正在热烈讨论）"
        for split in (False, True):
            with self.subTest(split=split):
                lines = [
                    f'<pre>    <font style="FONT-SIZE: 10.5pt">{first}</font></pre>',
                    f"<pre>{second}</pre>",
                    f'<pre><img src="{src}"></pre>',
                    f"<pre>     {caption}</pre>",
                ]
                body = ('</div><div class="Custom_UnionStyle">' if split else "").join(lines)
                html = f'<div class="wp_articlecontent"><div class="Custom_UnionStyle">{body}</div></div>'
                md = html_to_markdown(
                    html, base_url=src, image_sources={image_source_hash(src): src}
                )
                rendered = BeautifulSoup(MarkdownIt().render(md), "html.parser")
                self.assertEqual(
                    [p.get_text() for p in rendered.find_all("p")], [first, second, "", caption]
                )
                self.assertEqual(rendered.img["src"], local_image_url(src))
                self.assertIsNone(rendered.pre)

    def test_webplus_prose_preserves_breaks_and_requires_registered_photo(self) -> None:
        src = "https://dept.ustc.edu.cn/news.jpg"
        first = "同学们带来了精心准备的节目，老师也来到现场，<br>与大家一起分享喜悦。"
        second = "活动结束后，师生们一起合影留念，一同记录下这次难忘的活动。"
        html = (
            '<div class="wp_articlecontent"><div class="cas_content">'
            f"<pre>{first}</pre><pre>&nbsp;</pre><pre>{second}</pre>"
            f'<pre><img src="{src}"></pre></div></div>'
        )
        baseline = html_to_markdown(html, base_url=src, image_sources={})
        self.assertIn("```", baseline)
        result = html_to_markdown(html, base_url=src, image_sources={image_source_hash(src): src})
        rendered = BeautifulSoup(MarkdownIt().render(result), "html.parser")
        self.assertIsNone(rendered.pre)
        self.assertEqual(len(rendered.find_all("br")), 1)
        self.assertEqual(rendered.find_all("p")[1].get_text(), second)

    def test_webplus_photo_story_keeps_ambiguous_preformatted_blocks(self) -> None:
        src = "https://dept.ustc.edu.cn/_upload/article/images/news.jpg"
        first = "在学校举行的研讨会上，老师和同学们围绕实验室的研究工作展开交流。"
        photo = f'<pre><img src="{src}"></pre>'
        layout = '<div class="wp_articlecontent"><div class="Custom_UnionStyle">{}</div></div>'
        for block in [
            "<pre><code>示例代码</code></pre>",
            '<pre class="source">逐行展示程序。</pre>',
            '<pre><font style="color:red">特意强调的文字。</font></pre>',
            "<pre>院系名称    报名人数</pre>",
            "<pre>第一列\t第二列</pre>",
            "<pre>第一行\n第二行</pre>",
            "<pre>1. 会议主要议题</pre>",
            "<pre>示例 = 计算(数字)</pre>",
            "<pre>打印(文字)</pre>",
            "<pre>数据<br>----</pre>",
            "<pre><br>说明文字<br></pre>",
            "<pre>说明文字<br></pre>",
            "<pre>如果 输入 小于 零 则 返回</pre>",
            "<pre>项目　上午　下午<br>实训　八人　十人</pre>",
            "<pre>实验结果如下：<br>1. 示例</pre>",
            "<pre>一、会议主要议题</pre>",
            "<pre>    print('中文')</pre>",
            "<pre hidden>这段话不应作为可见文字。</pre>",
            '<pre><a href="/more">原始资料</a></pre>',
            "<pre><!--注-->一段注释</pre>",
            "<table><tr><td><pre>表内有单独的说明文字。</pre></td></tr></table>",
        ]:
            with self.subTest(block=block):
                html = layout.format(f"<pre>{first}</pre><pre>{first}</pre>{photo}{block}")
                md = html_to_markdown(
                    html, base_url=src, image_sources={image_source_hash(src): src}
                )
                rendered = BeautifulSoup(MarkdownIt().render(md), "html.parser")
                self.assertIsNone(rendered.find(["h2", "ol"]))
                if block.startswith("<table>"):
                    self.assertIn("表内有单独的说明文字。", rendered.get_text())
                else:
                    self.assertEqual(
                        [pre.get_text().strip() for pre in rendered.select("pre")[:2]],
                        [first, first],
                    )
        for html in [
            layout.format(f"<pre>{first}</pre>{photo}"),
            layout.format(f"<pre>{first}</pre><pre>{first}</pre>") + layout.format(photo),
            layout.format(f"<pre>{first}</pre><pre>{first}</pre>{photo}").replace(
                "Custom_UnionStyle", "code-samples"
            ),
        ]:
            self.assertIn(
                "```",
                html_to_markdown(html, base_url=src, image_sources={image_source_hash(src): src}),
            )

    def test_webplus_standalone_photo_blocks_render_in_article_order(self) -> None:
        base = "http://campus.ustc.edu.cn/story/"
        first = "https://campus.ustc.edu.cn/_upload/article/images/first.jpg"
        second = "https://campus.ustc.edu.cn/_upload/article/images/second.jpg"
        body = (
            '<div class="wp_articlecontent"><div class="Custom_UnionStyle">'
            '<p>活动回顾</p><pre><img src="/_upload/article/images/first.jpg" '
            'oldsrc="/_upload/article/images/first.jpg" _fcksavedurl="/read_image.jsp" '
            'alt="首图" <pre></pre>'
            '<pre> <img src="/_upload/article/images/second.jpg" alt="次图"> </pre>'
            "<pre><code>  keep\n  code</code></pre>"
            '<p><a href="/guide.pdf">材料</a></p></div></div>'
        )
        md = html_to_markdown(
            body,
            base_url=base,
            image_sources={image_source_hash(url): url for url in (first, second)},
            strict_image_sources=True,
        )
        rendered = BeautifulSoup(MarkdownIt().render(md), "html.parser")
        self.assertEqual(
            [(node.name, node.get_text()) for node in rendered.children if node.name],
            [("p", "活动回顾"), ("p", ""), ("p", ""), ("pre", "  keep\n  code\n"), ("p", "材料")],
        )
        self.assertEqual(
            [(img["src"], img["alt"]) for img in rendered.find_all("img")],
            [(local_image_url(first), "首图"), (local_image_url(second), "次图")],
        )
        self.assertEqual(rendered.a["href"], "https://campus.ustc.edu.cn/guide.pdf")

    def test_webplus_photo_blocks_preserve_unverified_content(self) -> None:
        base = "https://campus.ustc.edu.cn/story/"
        known = "https://campus.ustc.edu.cn/photo.jpg"
        external = "https://other.ustc.edu.cn/photo.jpg"
        image = '<img src="/photo.jpg" alt="照片">'
        sources = {image_source_hash(url): url for url in (known, external)}
        wrapper = '<div class="wp_articlecontent">{}</div>'
        for html in (
            f"<pre>{image}</pre>",
            wrapper.format(f'<pre class="language-html">{image}</pre>'),
            wrapper.format(f"<pre>原样 {image}</pre>"),
            wrapper.format(f"<pre><code>{image}</code></pre>"),
            wrapper.format(f'<pre><a href="/details">{image}</a></pre>'),
            wrapper.format(f"<pre>{image}<img src='/unknown.jpg'></pre>"),
            wrapper.format(f"<pre>{image}<!-- marker --></pre>"),
            wrapper.format(f"<div hidden><pre>{image}</pre></div>"),
            wrapper.format(f'<pre><img src="{external}"></pre>'),
            wrapper.format("<pre><img src='/unknown.jpg'></pre>"),
        ):
            with self.subTest(html=html):
                md = html_to_markdown(
                    html,
                    base_url=base,
                    image_sources=sources,
                    strict_image_sources=True,
                )
                self.assertIsNone(BeautifulSoup(MarkdownIt().render(md), "html.parser").img)

    def test_webplus_registered_legacy_gif_icon_stays_in_its_pre_block(self) -> None:
        base = "https://campus.ustc.edu.cn/story/"
        icon = "https://campus.ustc.edu.cn/__local/A/B/C/1234_FFFFFFFF_80.gif"
        md = html_to_markdown(
            f'<div class="wp_articlecontent"><pre><img src="{icon}"></pre></div>',
            base_url=base,
            image_sources={image_source_hash(icon): icon},
            strict_image_sources=True,
        )
        rendered = BeautifulSoup(MarkdownIt().render(md), "html.parser")
        self.assertEqual(
            rendered.select_one("pre code").get_text(), f"![]({local_image_url(icon)})\n"
        )
        self.assertIsNone(rendered.img)

    def test_image_tables_do_not_turn_into_code_in_layout_wrappers(self) -> None:
        url = "https://example.ustc.edu.cn/photo.jpg"
        local = local_image_url(url)
        table = '<table><tr><td><pre> <img src="/photo.jpg"> </pre></td></tr></table>'
        for block in (
            f"<dl><dt>相册</dt><dd>说明{table}作者</dd></dl>",
            f"<ul><li>相册<li>说明<li>作者{table}</li></li></li></ul>",
        ):
            with self.subTest(block=block):
                md = html_to_markdown(
                    block,
                    base_url=url,
                    image_sources={image_source_hash(url): url},
                    strict_image_sources=True,
                )
                self.assertIn(f"![]({local})", md)
                self.assertNotIn("~~~", md)
                self.assertNotIn("```", md)
                self.assertNotRegex(md, r"(?m)^    +\|")
                for label in ("相册", "说明", "作者"):
                    self.assertIn(label, md)

    def test_trailing_nested_items_restore_readable_tables_and_bulletin_content(self) -> None:
        base = "https://example.org/"
        photo = base + "photo.jpg"
        items = (
            '<a href="/start">简介</a>',
            "报名条件",
            "准备资料",
            "填报时间",
            "<table><tr><td>列甲</td><td>列乙</td></tr>"
            "<tr><td>第一栏</td><td>第二栏</td></tr></table>"
            "<h2>操作说明</h2><p><img src='/photo.jpg' alt='截图'></p>"
            "<ul><li>内项一</li><li>内项二</li></ul>"
            "<table><tr><td rowspan='2'>说明</td><td>甲</td></tr><tr><td>乙</td></tr></table>"
            "<p><a href='/guide.pdf'>指引</a></p>",
        )
        html = "<ol>" + "".join(f"<li>{item}" for item in items) + "</li>" * len(items) + "</ol>"
        md = html_to_markdown(
            html,
            base_url=base,
            image_sources={image_source_hash(photo): photo},
            strict_image_sources=True,
        )
        body = BeautifulSoup(MarkdownIt().enable("table").render(md), "html.parser")
        root = body.find("ol")
        bullets = root.find_all("li", recursive=False)
        self.assertEqual(
            [bullet.get_text(strip=True) for bullet in bullets[:-1]],
            ["简介", "报名条件", "准备资料", "填报时间"],
        )
        self.assertEqual(
            [cell.get_text() for cell in bullets[-1].select("table td")],
            ["列甲", "列乙", "第一栏", "第二栏", "说明", "甲", "乙", ""],
        )
        self.assertEqual(
            [node.get_text() for node in bullets[-1].select("ul > li")], ["内项一", "内项二"]
        )
        self.assertEqual(bullets[-1].find("h2").get_text(), "操作说明")
        self.assertEqual(
            [node.get("href") or node.get("src") for node in body.select("a, img")],
            [base + "start", local_image_url(photo), base + "guide.pdf"],
        )
        self.assertIsNone(body.find("pre"))

    def test_keep_real_nested_lists_and_ambiguous_item_boundaries(self) -> None:
        examples = (
            (
                '<ol start="4"><li>外项<ul><li>内项</li></ul></li><li>后项</li></ol>',
                "4. 外项\n   - 内项\n5. 后项",
            ),
            (
                "<ol><li>前段<li>中段</li><p>尾注</p></li><li>后项</li></ol>",
                "1. 前段- 中段\n\n   尾注\n2. 后项",
            ),
            (
                "<ul><li>前段<li>中段</li><li>后段</li></li></ul>",
                "- 前段- 中段\n  - 后段",
            ),
            ('<ul><li>前段<li class="hint">中段</li></li></ul>', "- 前段- 中段"),
            (
                "<pre><code><ol><li>示例<li>仍是示例</li></li></ol></code></pre>",
                "```\n1. 示例- 仍是示例\n```",
            ),
        )
        for html, expected in examples:
            with self.subTest(html=html):
                self.assertEqual(html_to_markdown(html), expected)

    def test_table_code_stays_code(self) -> None:
        url = "https://example.ustc.edu.cn/photo.jpg"
        md = html_to_markdown(
            '<table><tr><td><pre>example <img src="/photo.jpg" alt="示例"></pre>'
            "</td><td><code>value</code></td></tr></table>",
            base_url=url,
            image_sources={image_source_hash(url): url},
            strict_image_sources=True,
        )
        self.assertIn("example 示例", md)
        self.assertNotIn("/api/publications/images/", md)

    def test_literal_pipes_in_table_link_labels_keep_the_caption_and_url(self) -> None:
        url = "https://reports.example/story?edition=A%7CB&lang=zh"
        href = url.replace("&", "&amp;")
        md = html_to_markdown(
            f'<p><a href="{href}">表外|链接</a></p>'
            "<table><thead><tr><th>照片</th>"
            f'<th><a href="{href}">项目|资料</a></th></tr></thead><tbody>'
            f'<tr><td>图</td><td><a href="{href}"><em>| 中文标题</em> / 西|东</a>'
            f'<a href="{href}">已转义\\|符号</a></td></tr></tbody></table>'
        )
        self.assertIn(f"[表外|链接]({url})", md)
        self.assertIn(rf"[项目\|资料]({url})", md)
        self.assertIn(rf"[*\| 中文标题* / 西\|东]({url})", md)
        self.assertIn(rf"[已转义\|符号]({url})", md)
        rendered = MarkdownIt("commonmark").enable("table").render(md)
        table = BeautifulSoup(rendered, "html.parser").table
        self.assertEqual(
            [a.get_text() for a in table.find_all("a")],
            ["项目|资料", "| 中文标题 / 西|东", "已转义|符号"],
        )
        self.assertEqual([a["href"] for a in table.find_all("a")], [url] * 3)
        self.assertIn(
            "[`a|b`](https://reports.example/story)",
            html_to_markdown(
                '<table><tr><td><a href="https://reports.example/story">'
                "<code>a|b</code></a></td><td>示例</td></tr></table>"
            ),
        )

    def test_photo_caption_table_omits_repeated_plain_separator_pairs(self) -> None:
        base = "https://reports.example/news/"
        images = {image_source_hash(f"{base}{i}.jpg"): f"{base}{i}.jpg" for i in range(3)}
        rows = [
            f'<tr><td bgcolor="white"><p><img src="{i}.jpg"></p></td>'
            f'<td><a href="story-{i}"><em>| 资料 {i}</em></a></td></tr>'
            for i in range(3)
        ]
        table = '<table><colgroup><col width="80"><col width="320"></colgroup><tbody>'
        pair = "<tr><td><br/></td><td><br/></td></tr>" * 2
        options = {"base_url": base, "image_sources": images, "strict_image_sources": True}
        md = html_to_markdown(f"{table}{pair.join(rows)}</tbody></table>", **options)
        self.assertEqual(md, html_to_markdown(f"{table}{''.join(rows)}</tbody></table>", **options))
        self.assertEqual(md.count("/api/publications/images/"), 3)
        self.assertEqual(md.count(r"[\| 资料") + md.count(r"[*\| 资料"), 3)

    def test_photo_table_spacers_preserve_partial_or_structural_matches(self) -> None:
        row = '<tr><td><img src="photo.jpg"></td><td><a href="story.html">资料</a></td></tr>'
        blank = "<tr><td><br/></td><td><br/></td></tr>"
        grid = (blank * 2).join([row] * 3)
        cases = {
            "single blank pair": f"{row}{blank * 2}{row}",
            "irregular spacing": f"{row}{blank}{row}{blank * 3}{row}",
            "source row text": grid.replace("<tr><td><br/>", "<tr>附注<td><br/>", 1),
            "marked spacer": grid.replace("<td><br/>", '<td id="note"><br/>', 1),
            "styled break": grid.replace("<br/>", '<br class="keep"/>', 1),
            "empty input row": grid.replace("<br/>", "<input/>", 1),
            "merged cell": grid.replace("<td>", '<td rowspan="2">', 1),
            "column heading": grid.replace("<td>", "<th>", 1).replace("</td>", "</th>", 1),
            "missing photo": grid.replace('<img src="photo.jpg">', "无图", 1),
            "missing caption link": grid.replace('<a href="story.html">资料</a>', "资料", 1),
        }
        for case, body in cases.items():
            with self.subTest(case=case):
                source = f"<table><tbody>{body}</tbody></table>"
                with patch("ustc_crawler.markdown._remove_photo_table_spacers"):
                    baseline = html_to_markdown(source)
                self.assertEqual(html_to_markdown(source), baseline)

    def test_table_paragraphs_use_inline_breaks_and_keep_cell_formatting(self) -> None:
        md = html_to_markdown(
            "<p>前言</p><p>补充</p>"
            "<table><thead><tr><th>项目</th><th>说明</th><th>状态</th></tr></thead>"
            "<tbody><tr><td>课程</td><td><p>至少 &lt; 3 &amp; <strong>继续</strong></p>\n"
            "<!-- editor whitespace --><p><em>另见</em> "
            '<a href="https://example.invalid/program">指南</a>。</p>'
            "<p>第三段 [P]</p></td><td>开放</td></tr></tbody></table>"
        )
        self.assertTrue(md.startswith("前言\n\n补充\n\n"))
        self.assertEqual(md.count("&#10;"), 2)
        self.assertIn(
            "| 课程 | 至少 < 3 & **继续** &#10; *另见* "
            "[指南](https://example.invalid/program)。 &#10; 第三段 [P] | 开放 |",
            md.splitlines(),
        )
        body = BeautifulSoup(MarkdownIt().enable("table").render(md), "html.parser")
        self.assertEqual([len(row.find_all(["th", "td"])) for row in body.select("tr")], [3, 3])
        self.assertEqual(
            [node.get_text() for node in body.select("td strong, td em")], ["继续", "另见"]
        )
        self.assertEqual(body.select_one("td a")["href"], "https://example.invalid/program")

    def test_table_paragraphs_keep_existing_emphasis_delimiters(self) -> None:
        md = html_to_markdown(
            "<table><tr><th>项目</th><th>说明</th></tr><tr><td>课程</td>"
            "<td><p><strong>开班</strong></p><p><strong>（周二）</strong></p></td></tr></table>"
        )
        self.assertEqual(md.splitlines()[-1], "| 课程 | **开班** &#10; **（周二）** |")

        literal = html_to_markdown(
            "<table><tr><th>项目</th><th>说明</th></tr><tr><td>课程</td>"
            "<td><p>字面星号 **</p><p>末段</p></td></tr></table>"
        )
        self.assertEqual(literal.splitlines()[-1], r"| 课程 | 字面星号 \*\* &#10; 末段 |")

    def test_table_paragraphs_leave_imported_bold_and_cross_paragraph_formatting(self) -> None:
        table = (
            "<table><tr><th>项目</th><th>说明</th><th>其他</th></tr>"
            "<tr><td>课程</td><td>{}</td><td><p>安全前段</p><p>安全末段</p></td></tr></table>"
        )
        for html, text in (
            (
                "<p>第一段</p><p><strong>报名须知：</strong>请看原文</p>",
                "第一段  **报名须知：**请看原文",
            ),
            (
                "<p>前<strong>（甲</strong>后</p><p>前<strong>（甲</strong>后</p>",
                "前**（甲**后  前**（甲**后",
            ),
            (
                "<p>更新 ~旧版</p><p>末段~ 归档</p>",
                "更新 ~旧版  末段~ 归档",
            ),
        ):
            with self.subTest(html=html):
                md = html_to_markdown(table.format(html))
                self.assertEqual(
                    md.splitlines()[-1], f"| 课程 | {text} | 安全前段 &#10; 安全末段 |"
                )

    def test_table_paragraphs_leave_ambiguous_cells_alone(self) -> None:
        table = "<table><tr><td>项目</td><td>说明</td></tr><tr><td>课程</td>{}</tr></table>"
        for cell in (
            "<td><p>第一段</p><p>&nbsp;</p><p>末段</p></td>",
            "<td><p>第一段</p><p><br></p><p>末段</p></td>",
            "<td><p>第一段<br>续行</p><p>末段</p></td>",
            "<td><p>第一段</p>前置字<p>末段</p></td>",
            "<td><p>第一段</p><div>混合块</div><p>末段</p></td>",
            "<td><p>第一段</p><ul><li>列表</li></ul><p>末段</p></td>",
            "<td><p>第一段</p><p><code>保留代码</code>末段</p></td>",
            "<td><p>第一段</p><p><span class='katex'>公式</span>末段</p></td>",
            "<td><p>第一段</p><p style='display:inline'>末段</p></td>",
            "<td><p>第一段</p><p hidden>末段</p></td>",
            "<td><p>第一段<p>嵌套段</p></p><p>末段</p></td>",
            "<td><p>第一段 | 字面竖线</p><p>末段</p></td>",
            "<td><p>第一段 &lt;br&gt; 字面标记</p><p>末段</p></td>",
            "<td><p>第一段</p><p>末段</p></td><td>多一列</td>",
            "<td colspan='2'><p>第一段</p><p>末段</p></td>",
            "<td rowspan='2'><p>第一段</p><p>末段</p></td>",
            "<th><p>第一段</p><p>末段</p></th>",
        ):
            with self.subTest(cell=cell):
                md = html_to_markdown(table.format(cell))
                self.assertNotIn("&#10;", md)
                self.assertIn("第一段", md)
                self.assertIn("末段", md)
        for entity in ("&#10;", "&#xA;", "&NewLine;"):
            with self.subTest(entity=entity):
                literal = entity.replace("&", "&amp;")
                md = html_to_markdown(
                    table.format(f"<td><p>字面 {literal} 内容</p><p>末段</p></td>")
                )
                self.assertEqual(md.splitlines()[-1], f"| 课程 | 字面 {entity} 内容  末段 |")

        nested = table.format("<td><p>第一段</p><p>末段</p></td>")
        for wrapper in (
            "<table><tr><td>{}</td><td>邻格</td></tr></table>",
            "<ul><li>标题{}</li></ul>",
            "<pre>{}</pre>",
        ):
            with self.subTest(wrapper=wrapper):
                self.assertNotIn("&#10;", html_to_markdown(wrapper.format(nested)))

    def test_table_paragraph_breaks_keep_registered_images_in_place(self) -> None:
        url = "https://example.ustc.edu.cn/hall.jpg"
        md = html_to_markdown(
            "<table><tr><td>项目</td><td>说明</td></tr><tr><td>课程</td>"
            '<td><p><img src="/hall.jpg" alt="场馆|示意">第一段</p>'
            '<p><img src="file:///local/placeholder.png">末段</p></td></tr></table>',
            base_url=url,
            image_sources={image_source_hash(url): url},
            strict_image_sources=True,
        )
        self.assertEqual(
            md.splitlines()[-1],
            rf"| 课程 | ![场馆\|示意]({local_image_url(url)})第一段 &#10; 末段 |",
        )

    def test_webplus_notice_signature_and_imprint_use_regular_text(self) -> None:
        markup = (
            '<div class="wp_articlecontent"><div class="Custom_UnionStyle">'
            "<pre><code>print('example')</code></pre>"
            "<pre>　　示例大学文学院</pre>\n<pre>　　二○一六年元月十二日</pre>"
            "<pre>&nbsp;</pre><pre> </pre>"
            '<table border="1"><tbody><tr><td width="80"><pre>主题词：课程 通知</pre></td></tr>'
            "<tr><td><pre>抄 送：各单位</pre></td></tr>"
            "<tr><td><pre>示例大学文学院&nbsp;2016年1月12日印发</pre></td></tr></tbody></table>"
            '<p><a href="/manual.pdf">原始说明</a></p></div></div>'
        )
        self.assertEqual(
            html_to_markdown(markup, base_url="https://example.invalid/"),
            "```\nprint('example')\n```\n\n"
            "示例大学文学院\n\n二○一六年元月十二日\n\n"
            "|  |\n| --- |\n| 主题词：课程 通知 |\n| 抄 送：各单位 |\n"
            "| 示例大学文学院\xa02016年1月12日印发 |\n\n"
            "[原始说明](https://example.invalid/manual.pdf)",
        )

    def test_webplus_notice_footer_keeps_unverified_preformatted_content(self) -> None:
        wrapper = '<div class="wp_articlecontent"><div class="Custom_UnionStyle">{}</div></div>'
        valid_pair = "<pre>　　示例大学文学院</pre><pre>　　二○一六年六月二十八日</pre>"
        for unverified in (
            valid_pair.replace("　　示例", "示例"),
            valid_pair.replace("年六月", "年"),
            valid_pair.replace("<pre>", '<pre lang="zh">', 1),
            valid_pair.replace("示例大学文学院", "<code>示例大学文学院</code>"),
            valid_pair.replace("</pre><pre>", "</pre>独立文字<pre>"),
        ):
            with self.subTest(unverified=unverified):
                self.assertEqual(html_to_markdown(wrapper.format(unverified)).count("```"), 4)
        self.assertEqual(html_to_markdown(valid_pair).count("```"), 4)
        self.assertEqual(
            html_to_markdown(wrapper.format(valid_pair.replace("文学院", "文学院委员会"))),
            "示例大学文学院委员会\n\n二○一六年六月二十八日",
        )

        imprint = (
            "<table><tr><td><pre>主题词：课程</pre></td></tr>"
            "<tr><td><pre>抄送：各单位</pre></td></tr>"
            "<tr><td><pre>示例大学文学院 2016年6月28日印发</pre></td></tr></table>"
        )
        for unrelated in (
            imprint.replace("主题词", "关键词"),
            imprint.replace("示例大学文学院", "另一个学院"),
            imprint.replace("<td>", '<td rowspan="2">', 1),
            imprint.replace("课程", "<code>课程</code>"),
            imprint.replace("课程", "课程\n另起一行"),
            imprint.replace("</table>", "<tr><td>附注</td></tr></table>"),
            "<p>中间内容</p>" + imprint,
        ):
            with self.subTest(unrelated=unrelated):
                self.assertIn(
                    "``` 抄送：各单位 ```", html_to_markdown(wrapper.format(valid_pair + unrelated))
                )
        self.assertIn("``` 抄送：各单位 ```", html_to_markdown(wrapper.format(imprint)))

    def test_webplus_appointment_notice_preserves_its_terminal_attachment(self) -> None:
        wrapper = '<div class="wp_articlecontent"><div class="Custom_UnionStyle">{}</div></div>'
        signed = (
            "<pre>　　示例学院委员会</pre><pre>　　二○一六年六月二十八日</pre><pre>&nbsp;</pre>"
        )
        notice = (
            "<pre>&nbsp;</pre><pre>各党总支，各系、部：</pre>"
            "<pre>　　经学院党委会议研究，同意支部选举结果：</pre>"
            "<pre>　　某某同志任支部书记。</pre><pre>　　特此通知。</pre>"
            "<pre>&nbsp;</pre><pre>　　中共示例大学</pre>"
        )
        attachment = (
            '<pre>附：<a href="/_upload/article/files/12/notice.doc" '
            'oldsrc="/_upload/article/files/12/notice.doc" '
            '_fcksavedurl="https://stale.example.invalid/different.doc">关于某某同志任职的通知</a></pre>'
        )
        expected_link = "[关于某某同志任职的通知](https://example.ustc.edu.cn/_upload/article/files/12/notice.doc)"

        def convert(body: str) -> str:
            return html_to_markdown(
                wrapper.format(body), base_url="http://example.ustc.edu.cn/notice.htm"
            )

        self.assertEqual(
            convert(notice + signed + attachment),
            "各党总支，各系、部：\n\n经学院党委会议研究，同意支部选举结果：\n\n"
            "某某同志任支部书记。\n\n特此通知。\n\n中共示例大学\n\n"
            "示例学院委员会\n\n二○一六年六月二十八日\n\n附：" + expected_link,
        )
        for different_attachment in (
            attachment.replace(
                'oldsrc="/_upload/article/files/12/notice.doc"', 'oldsrc="/different.doc"'
            ),
            attachment.replace(
                "_upload/article/files/12/notice.doc", "_upload/article/files/../notice.doc"
            ),
            attachment.replace("notice.doc", "notice.doc?next=1"),
            attachment.replace('href="/_upload', 'href="https://foreign.invalid/_upload'),
            attachment.replace("关于某某同志任职的通知", "<strong>关于某某同志任职的通知</strong>"),
            attachment.replace("</a></pre>", "</a>附加内容</pre>"),
            attachment + "<p>后续正文</p>",
        ):
            with self.subTest(different_attachment=different_attachment):
                md = convert(notice + signed + different_attachment)
                self.assertIn("```\n各党总支，各系、部：\n```", md)
                self.assertNotIn("](https://", md)
        for other_body in (
            notice.replace("某某同志任支部书记。", "<code>某某同志任支部书记。</code>"),
            notice.replace("特此通知。", "测试代码。"),
            notice.replace("特此通知。", "特此通知。\n另一行"),
        ):
            md = convert(other_body + signed + attachment)
            self.assertIn(expected_link, md)
            self.assertIn("```\n各党总支，各系、部：\n```", md)

    def test_table_superscript_footnotes_keep_the_source_symbols(self) -> None:
        md = html_to_markdown(
            "<table><tr><th>备注</th><th>引用</th></tr><tr>"
            "<td>指引<sup><span>*</span></sup><sup>**</sup>凭证"
            "<sup>¥</sup><sup>■</sup><sup>□</sup></td>"
            '<td><a href="https://example.invalid/notes">说明</a><sup>†</sup><sup>‡</sup></td>'
            "</tr></table><p><sup>*</sup> 说明事项</p>"
        )
        self.assertIn(
            r"| 指引^\*^^\*\*^凭证^¥^^■^^□^ | [说明](https://example.invalid/notes)^†^^‡^ |", md
        )
        self.assertTrue(md.endswith(r"\* 说明事项"))

    def test_table_superscript_footnotes_keep_isolated_citations_and_safe_bold(self) -> None:
        md = html_to_markdown(
            "<table><tr><th>备注</th><th>记录</th></tr><tr>"
            "<td>见[1]。<strong>小结<sup>†</sup></strong>，校对<sup>‡</sup>。</td>"
            "<td><strong>条目</strong><strong><sup>*</sup></strong>，</td>"
            "</tr></table>"
        )
        self.assertIn(r"| 见[1]。**小结^†^**，校对^‡^。 | **条目****^\*^**， |", md)

    def test_table_superscript_footnotes_leave_ambiguous_contexts_alone(self) -> None:
        for cell, expected in (
            ("普通星号 * 与 ** 和 <sup>2</sup>", r"普通星号 \* 与 \*\* 和 2"),
            ("<strong>加粗<sup>*</sup></strong>接续", r"**加粗\***接续"),
            (
                '<a href="https://example.invalid/notes">说明<sup>*</sup></a>',
                r"[说明\*](https://example.invalid/notes)",
            ),
            ("$x^2$ 与 <sup>*</sup>", r"$x^2$ 与 \*"),
            ("x^2 和 <sup>†</sup>", "x^2 和 †"),
            ("++编辑说明<sup>†</sup>++", "++编辑说明†++"),
            (
                "另见 https://example.invalid/path<sup>*</sup>",
                r"另见 https://example.invalid/path\*",
            ),
            ("代码 <code>A*B</code> 与 <sup>*</sup>", r"代码 `A*B` 与 \*"),
            ("<math><mi>x</mi></math> 与 <sup>*</sup>", r"x 与 \*"),
            ("<sup> *</sup>与<sup><strong>*</strong></sup>", r"\*与**\***"),
            (r"原文\<sup>*</sup>下文", r"原文\\*下文"),
            ("原文|<sup>*</sup>下文", r"原文|\*下文"),
            ("原文 `x`<sup>*</sup>下文", r"原文 `x`\*下文"),
            ("原文 [<sup>*</sup>](entry)", r"原文 [\*](entry)"),
            ("见![1]与<sup>*</sup>", r"见\![1]与\*"),
            ("见[1][2]与<sup>*</sup>", r"见[1][2]与\*"),
            ("见[1] [2]与<sup>*</sup>", r"见[1] [2]与\*"),
            ("见[1](/附件)与<sup>*</sup>", r"见[1](/附件)与\*"),
            ("见([1])与<sup>*</sup>", r"见([1])与\*"),
            ("[1]: 附件<sup>*</sup>", r"[1]: 附件\*"),
            ("<strong>加粗<sup>*</sup>后续</strong>。", r"**加粗\*后续**。"),
            ("<strong><b>加粗<sup>*</sup></b></strong>。", r"****加粗\*****。"),
            ("<strong>尾空格<sup>* </sup></strong>。", r"**尾空格\*** 。"),
            ("<strong><em>加粗</em><sup>*</sup></strong>。", r"***加粗*\***。"),
            ("<strong>加粗<sup>*</sup></strong><strong>后续</strong>。", r"**加粗\*****后续**。"),
        ):
            with self.subTest(cell=cell):
                md = html_to_markdown(
                    f"<table><tr><th>甲</th><th>乙</th></tr><tr><td>{cell}</td><td>值</td></tr></table>"
                )
                self.assertEqual(md.splitlines()[-1], f"| {expected} | 值 |")

    def test_table_images_use_the_registered_source_in_place(self) -> None:
        base = "https://example.ustc.edu.cn/news/1"
        url = "https://example.ustc.edu.cn/hall.jpg"
        local = local_image_url(url)
        md = html_to_markdown(
            '<table><tr><th><img src="/hall.jpg" alt="场馆"></th><th>介绍</th></tr>'
            '<tr><td><p><a href="/visit"><span><img data-src="/hall.jpg" '
            'alt="东|西" title="一|二"></span></a></p></td><td>预约</td></tr>'
            '<tr><td><img src="/private.jpg" alt="未登记"><img src="data:,abc"></td>'
            '<td><img src="/hall.jpg"></td></tr></table>',
            base_url=base,
            image_sources={image_source_hash(url): url},
            strict_image_sources=True,
        )
        self.assertEqual(
            md.splitlines(),
            [
                f"| ![场馆]({local}) | 介绍 |",
                "| --- | --- |",
                f'| [![东\\|西]({local} "一\\|二")](https://example.ustc.edu.cn/visit) | 预约 |',
                f"|  | ![]({local}) |",
            ],
        )

    def test_table_image_labels_cannot_add_columns_or_new_rows(self) -> None:
        url = "https://example.ustc.edu.cn/hall.jpg"
        md = html_to_markdown(
            '<h2>非表格<img src="/hall.jpg" alt="标题"></h2>'
            '<table><tr><td><img src="/hall.jpg" alt="a]&#10;| [b" '
            'title="说明&#10;| &quot;图&quot;"></td><td>右栏</td></tr></table>',
            base_url=url,
            image_sources={image_source_hash(url): url},
            strict_image_sources=True,
        )
        self.assertEqual(md.count("!["), 1)
        self.assertIn("## 非表格标题", md)
        self.assertEqual(
            md.splitlines()[-1],
            rf'| ![a\] \| \[b]({local_image_url(url)} "说明 \| \"图\"") | 右栏 |',
        )

    def test_static_webplus_form_keeps_paragraphs_links_and_registered_images(self) -> None:
        base = "https://fc.ustc.edu.cn/2025/page.htm"
        image = "https://news.ustc.edu.cn/picture.jpg"
        html = (
            '<div class="wp_articlecontent"><form>\n'
            '<p class="vsbcontentstart"><span>会议纪要</span></p>'
            f'<p><img src="{image}" alt="会场"></p>'
            '<p>参见<a href="/news.htm">原文</a>。</p></form><p><br></p></div>'
        )
        self.assertEqual(image_source_urls(html, base_url=base), (image,))
        self.assertEqual(
            html_to_markdown(
                html,
                base_url=base,
                image_sources={image_source_hash(image): image},
                strict_image_sources=True,
            ),
            f"会议纪要\n\n![会场]({local_image_url(image)})"
            "\n\n参见[原文](https://fc.ustc.edu.cn/news.htm)。",
        )

    def test_unrelated_or_interactive_forms_in_webplus_stay_out(self) -> None:
        article = '<p>检索提示</p><p>登录说明<img src="/icon.png"></p>'
        content = '<div class="wp_articlecontent">{}</div>'
        for block in (
            f"<form>{article}</form>",
            content.format(f"<div><form>{article}</form></div>"),
            content.format(f'<form action="/login">{article}</form>'),
            content.format(f'<form name="search">{article}</form>'),
            content.format("<form><p>检索</p><p><br></p></form>"),
            content.format(f"<form>{article}<p><input></p></form>"),
            content.format(f"<form><p><button>提交</button></p>{article}</form>"),
            content.format(f"<form><form>{article}</form></form>"),
            content.format(f"<form>工具栏{article}</form>"),
            content.format(f'<form>{article}<p><span role="button">提交</span></p></form>'),
            f"<div hidden>{content.format(f'<form>{article}</form>')}</div>",
            content.format(f"<form>{article}<p hidden>隐藏</p></form>"),
            content.format(f"<form>{article}<p contenteditable>填写信息</p></form>"),
            content.format(f'<form>{article}<p><span onclick="submit()">查询</span></p></form>'),
        ):
            with self.subTest(block=block):
                self.assertEqual(html_to_markdown("<p>正文</p>" + block), "正文")
                self.assertEqual(image_source_urls(block, base_url="https://fc.ustc.edu.cn/"), ())

    def test_news_form_in_layout_tables_keeps_paragraphs_and_files(self) -> None:
        html = (
            '<table><tbody><tr><td><form name="_newscontent_fromname">'
            '<table><tr><td><p>各有关单位：</p><p>请参阅<a href="/form.pdf">申请表</a>。</p>'
            '<p><img src="/map.jpg"></p></td></tr></table>'
            "</form></td></tr><tr><td><br></td></tr></tbody></table>"
        )
        base = "https://kyb.ustc.edu.cn/news/1.htm"
        src = "https://kyb.ustc.edu.cn/map.jpg"
        self.assertEqual(image_source_urls(html, base_url=base), (src,))
        md = html_to_markdown(
            html,
            base_url=base,
            image_sources={image_source_hash(src): src},
            strict_image_sources=True,
        )
        self.assertEqual(
            md,
            "各有关单位：\n\n请参阅[申请表](https://kyb.ustc.edu.cn/form.pdf)。"
            f"\n\n![]({local_image_url(src)})",
        )

    def test_news_form_preserves_data_table_and_continuation_outside_vsb_content(self) -> None:
        html = (
            '<form name="_newscontent_fromname"><div class="date">昨天</div>'
            '<div id="vsb_content_2"><div class="v_news_content"><p>课表</p>'
            "<table><tr><th>课程</th><th>地点</th></tr><tr><td>化学</td><td>教室</td></tr>"
            '</table></div></div><p class="Custom_UnionStyle">下周开课</p>'
            '<p><a href="/next">下一篇</a></p></form>'
        )
        md = html_to_markdown(html)
        self.assertIn("课表", md)
        self.assertIn("| 课程 | 地点 |", md)
        self.assertIn("| 化学 | 教室 |", md)
        self.assertIn("下周开课", md)
        self.assertNotIn("昨天", md)
        self.assertNotIn("下一篇", md)

    def test_empty_news_section_and_interactive_forms_stay_out(self) -> None:
        for form in (
            '<form name="_newscontent_fromname"><div class="v_news_content"></div>'
            '<p><a href="/prev">上一篇</a></p></form>',
            '<form name="_newscontent_fromname" action="/login"><p>账户</p></form>',
            '<form name="_newscontent_fromname"><input type="hidden"><p>登录</p></form>',
            '<form name="_newscontent_fromname"><textarea>留言</textarea></form>',
            '<form name="_newscontent_fromname"><button>提交</button></form>',
            '<form name="_newscontent_fromname"><select><option>选项</option></select></form>',
            '<form name="_newscontent_fromname"><form><p>嵌套表单</p></form></form>',
            '<form name="search"><p>检索</p></form>',
        ):
            with self.subTest(form=form):
                self.assertEqual(html_to_markdown("<p>正文</p>" + form), "正文")

    def test_news_form_keeps_a_second_data_row_and_unlabelled_columns(self) -> None:
        for extra in ("</tr><tr><td>乙</td>", "<td>乙</td>"):
            with self.subTest(extra=extra):
                html = (
                    '<form name="_newscontent_fromname"><table><tr><td><p>第一行</p>'
                    f"<p>甲</p></td>{extra}</tr></table></form>"
                )
                md = html_to_markdown(html)
                self.assertIn("| --- |", md)
                self.assertIn("甲", md)
                self.assertIn("乙", md)

    def test_headings_lists_tables_and_images_survive(self) -> None:
        html = (
            "<div><h2>一、总则</h2><p>第一段</p><ul><li>甲</li><li>乙</li></ul>"
            "<table><tr><th>A</th></tr><tr><td>1</td></tr></table>"
            "<p><img src='https://x.ustc.edu.cn/a.png' alt='示意图'></p></div>"
        )
        md = html_to_markdown(html)
        self.assertIn("## 一、总则", md)
        self.assertIn("- 甲", md)
        self.assertIn("| A |", md)
        self.assertIn("![示意图](https://x.ustc.edu.cn/a.png)", md)

    def test_strip_selectors_remove_site_chrome(self) -> None:
        html = "<div><p>正文</p><div class='footer-sign'> XX大学 版权所有</div></div>"
        md = html_to_markdown(html, strip_selectors=(".footer-sign",))
        self.assertIn("正文", md)
        self.assertNotIn("版权所有", md)

    def test_script_style_and_base64_images_removed(self) -> None:
        html = (
            "<div><script>var x=1;</script><style>p{}</style>"
            "<img src='data:image/png;base64,AAAA'>"
            "<p>内容</p></div>"
        )
        md = html_to_markdown(html)
        self.assertEqual(md, "内容")

    def test_empty_input(self) -> None:
        self.assertEqual(html_to_markdown(""), "")

    def test_relative_image_src_is_absolutized_with_base_url(self) -> None:
        html = "<div><p><img src='/__local/a.jpg' alt='图'></p></div>"
        md = html_to_markdown(html, base_url="https://www.ustc.edu.cn/info/1/2.htm")
        self.assertIn("![图](https://www.ustc.edu.cn/__local/a.jpg)", md)

    def test_bwc_ueditor_upload_spacer_is_omitted_but_real_and_linked_images_survive(self) -> None:
        base = "https://bwc.ustc.edu.cn/2026/0921/c5670a754089/page.htm"
        spacer = (
            "https://bwc.ustc.edu.cn/2026/0921/c5670a754089/"
            "ueditor/themes/default/images/spacer.gif"
        )
        html = (
            '<p>材料如下：<img src="' + spacer + '" title="正在上传...">正文继续</p>'
            '<p><img src="https://maps.ustc.edu.cn/embed/map.png" alt="校园地图"></p>'
            '<p><a href="/files/map-guide.pdf"><img src="'
            + spacer
            + '" title="正在上传...">地图附件</a></p>'
            '<p><img src="https://other.ustc.edu.cn/ueditor/themes/default/images/spacer.gif" '
            'title="正在上传..."></p>'
        )

        self.assertEqual(
            image_source_urls(html, base_url=base),
            (
                "https://maps.ustc.edu.cn/embed/map.png",
                spacer,
                "https://other.ustc.edu.cn/ueditor/themes/default/images/spacer.gif",
            ),
        )
        markdown = html_to_markdown(html, base_url=base)
        self.assertIn("材料如下：正文继续", markdown)
        self.assertIn("![校园地图](https://maps.ustc.edu.cn/embed/map.png)", markdown)
        self.assertIn("地图附件", markdown)
        self.assertIn("https://bwc.ustc.edu.cn/files/map-guide.pdf", markdown)
        self.assertIn(
            "https://other.ustc.edu.cn/ueditor/themes/default/images/spacer.gif", markdown
        )
        self.assertEqual(markdown.count("正在上传..."), 2)

    def test_lazy_data_src_is_absolutized_with_base_url(self) -> None:
        html = "<div><p><img data-src='/__local/b.jpg' alt='懒加载'></p></div>"
        md = html_to_markdown(html, base_url="https://www.ustc.edu.cn/info/1/2.htm")
        self.assertIn("![懒加载](https://www.ustc.edu.cn/__local/b.jpg)", md)

    def test_srcset_candidates_are_absolutized_with_base_url(self) -> None:
        html = "<div><p><img src='/a.jpg' srcset='/a.jpg 1x, /a@2x.jpg 2x' alt='图'></p></div>"
        md = html_to_markdown(html, base_url="https://www.ustc.edu.cn/info/1/2.htm")
        self.assertIn("https://www.ustc.edu.cn/a.jpg", md)
        self.assertNotIn("srcset='/", md)

    def test_registered_images_use_local_urls_and_keep_repeated_positions(self) -> None:
        base_url = "https://www.ustc.edu.cn/info/1/2.htm"
        first = "https://www.ustc.edu.cn/a.jpg"
        second = "https://www.ustc.edu.cn/b.jpg"
        sources = {image_source_hash(url): url for url in (first, second)}
        html = (
            "<p><img data-src='/a.jpg' alt='第一张'>中间"
            "<img src='/b.jpg' alt='第二张'>末尾"
            "<img src='/a.jpg' alt='第一张重复'></p>"
        )

        md = html_to_markdown(
            html,
            base_url=base_url,
            image_sources=sources,
            strict_image_sources=True,
        )

        first_local = local_image_url(first)
        second_local = local_image_url(second)
        self.assertEqual(md.count(first_local), 2)
        self.assertEqual(md.count(second_local), 1)
        self.assertLess(md.index(first_local), md.index(second_local))
        self.assertLess(md.index(second_local), md.rindex(first_local))
        self.assertIn("![第一张]", md)
        self.assertIn("![第二张]", md)

    def test_strict_registered_images_drop_unknown_sources(self) -> None:
        known = "https://www.ustc.edu.cn/known.jpg"
        md = html_to_markdown(
            "<p><img src='/known.jpg' alt='已登记'><img src='/unknown.jpg' alt='未知'></p>",
            base_url="https://www.ustc.edu.cn/info/1/2.htm",
            image_sources={image_source_hash(known): known},
            strict_image_sources=True,
        )
        self.assertIn(local_image_url(known), md)
        self.assertNotIn("unknown.jpg", md)

    def test_nested_paragraph_layout_whitespace_does_not_double_indent(self) -> None:
        md = html_to_markdown("<p>\u3000<span>\xa0 </span><span>正文</span>之后</p>")
        self.assertEqual(md, "正文之后")

    def test_paragraph_cleanup_preserves_code_layout_whitespace(self) -> None:
        soup = BeautifulSoup("<p><code>  code\n  line</code></p>", "html.parser")
        _strip_paragraph_layout_whitespace(soup)
        self.assertEqual(soup.code.string, "  code\n  line")

    def test_relative_src_kept_without_base_url(self) -> None:
        html = "<div><p><img src='/__local/a.jpg' alt='图'></p></div>"
        md = html_to_markdown(html)
        self.assertIn("![图](/__local/a.jpg)", md)

    def test_relative_link_href_is_absolutized_with_base_url(self) -> None:
        html = (
            "<div><p><a href='/_upload/article/files/ab/cd/x.docx'>附件下载</a>"
            "<a href='../../0901/c1a2/page.htm'>相关文章</a></p></div>"
        )
        md = html_to_markdown(
            html, base_url="https://mba.ustc.edu.cn/2026/0729/c20772a748934/page.htm"
        )
        self.assertIn("[附件下载](https://mba.ustc.edu.cn/_upload/article/files/ab/cd/x.docx)", md)
        self.assertIn("[相关文章](https://mba.ustc.edu.cn/2026/0901/c1a2/page.htm)", md)

    def test_non_http_links_are_left_untouched(self) -> None:
        html = (
            "<div><p><a href='mailto:a@ustc.edu.cn'>邮箱</a>"
            "<a href='javascript:void(0)'>按钮</a>"
            "<a href='#section'>锚点</a></p></div>"
        )
        md = html_to_markdown(html, base_url="https://x.ustc.edu.cn/info/1/2.htm")
        self.assertIn("[邮箱](mailto:a@ustc.edu.cn)", md)
        self.assertIn("[按钮](javascript:void(0))", md)
        self.assertIn("[锚点](#section)", md)

    def test_literal_exclamation_before_mailto_link_is_escaped(self) -> None:
        md = html_to_markdown(
            '<p>告诉我吧!<a href="mailto:iread@ustc.edu.cn">我是iread@ustc.edu.cn哦</a>~</p>'
        )

        self.assertIn(
            r"告诉我吧\![我是iread@ustc.edu.cn哦](mailto:iread@ustc.edu.cn)~",
            md,
        )
        self.assertNotIn(
            "告诉我吧![我是iread@ustc.edu.cn哦]",
            md,
        )

    def test_relative_link_kept_without_base_url(self) -> None:
        html = "<div><p><a href='/_upload/x.docx'>附件</a></p></div>"
        md = html_to_markdown(html)
        self.assertIn("[附件](/_upload/x.docx)", md)

    def test_video_player_renders_link_to_media(self) -> None:
        html = (
            "<div class='wp_articlecontent'><p>"
            "<div class='wp_video_player' "
            "sudy-wp-src='/_upload/article/videos/f0/2f/1c19876f.mp4' "
            "sudyfile-attr=\"{'title':'2021032539014229.mp4'}\"></div>"
            "</p></div>"
        )
        md = html_to_markdown(
            html, base_url="https://biotraining.ustc.edu.cn/2022/0303/c26359a547647/page.htm"
        )
        self.assertIn(
            "[视频: 2021032539014229.mp4]"
            "(https://biotraining.ustc.edu.cn/_upload/article/videos/f0/2f/1c19876f.mp4)",
            md,
        )

    def test_standalone_embedded_audio_and_video_become_links(self) -> None:
        html = (
            "<p>片段：<embed type='application/x-shockwave-flash' "
            "src='//media.example.edu/video/clip.mp4#t=12'></p>"
            "<p><embed src='../audio/recording.mp3'></p>"
        )
        md = html_to_markdown(html, base_url="https://news.ustc.edu.cn/2026/0601/page.htm")

        self.assertIn("片段：[视频](https://media.example.edu/video/clip.mp4#t=12)", md)
        self.assertIn("[音频](https://news.ustc.edu.cn/2026/audio/recording.mp3)", md)

    def test_embedded_media_does_not_replace_links_or_protected_content(self) -> None:
        html = (
            "<p><a href='/article'>原有链接<embed src='/media/linked.mp4'></a></p>"
            "<pre><embed src='/media/code.mp4'></pre>"
            "<p><embed hidden src='/media/hidden.mp4'></p>"
            "<p><embed style='display:block' src='/media/styled.mp4'></p>"
        )
        md = html_to_markdown(html, base_url="https://news.ustc.edu.cn/info/page.htm")

        self.assertIn("[原有链接](https://news.ustc.edu.cn/article)", md)
        self.assertNotIn("[视频]", md)
        self.assertNotIn("[音频]", md)

    def test_embedded_media_rejects_unsafe_private_and_unsupported_targets(self) -> None:
        html = (
            "<embed src='javascript:play.mp4'>"
            "<embed src='http://127.0.0.1/private.mp4'>"
            "<embed src='http://localhost/private.mp3'>"
            "<embed src='https://user:pass@media.example.edu/private.mp4'>"
            "<embed src='https://[::1]/private.mp4'>"
            "<embed src='https://[invalid/media.mp4'>"
            "<embed src='/media/stream.m3u8'>"
            "<embed src='#player'>"
        )
        md = html_to_markdown(html, base_url="https://news.ustc.edu.cn/info/page.htm")

        self.assertNotIn("[视频]", md)
        self.assertNotIn("[音频]", md)

    def test_vurl_image_stays_an_image_and_video_poster_is_dropped(self) -> None:
        source_url = "https://news.ustc.edu.cn/images/vsb.jpg"
        html = (
            '<p><img vurl="https://news.ustc.edu.cn/media/video.mp4" '
            'src="/images/vsb.jpg" alt="现场"></p>'
            '<video poster="https://img-xhpfm.example/poster.jpg" '
            'src="/media/video.mp4"></video>'
        )
        md = html_to_markdown(
            html,
            base_url="https://news.ustc.edu.cn/info/1056/90586.htm",
            image_sources={image_source_hash(source_url): source_url},
            strict_image_sources=True,
        )

        self.assertIn(f"![现场]({local_image_url(source_url)})", md)
        self.assertIn("[视频](https://news.ustc.edu.cn/media/video.mp4)", md)
        self.assertNotIn("img-xhpfm.example", md)
        self.assertEqual(
            image_source_urls(html, base_url="https://news.ustc.edu.cn/info/1056/90586.htm"),
            (source_url,),
        )

    def test_images_in_paragraphs_wrapped_by_a_heading_keep_block_order(self) -> None:
        base = "https://www.ustc.edu.cn/info/1364/2086.htm"
        first = "https://www.ustc.edu.cn/__local/first.jpg"
        second = "https://www.ustc.edu.cn/__local/second.jpg"
        icon = "https://www.ustc.edu.cn/__local/icon.jpg"
        images = {image_source_hash(url): url for url in (first, second, icon)}
        html = """<div><h3>
        <p>第一段文字</p>
        <p><a href="/photo-info"><img src="/__local/first.jpg" alt="第一张照片"></a></p>
        <p>两张照片之间的文字</p>
        <p><img src="/__local/second.jpg" alt="第二张照片"></p>
        <p><img src="/__local/unregistered.jpg" alt="未登记图片"></p>
        </h3><h3>普通标题<img src="/__local/icon.jpg" alt="校徽"></h3></div>"""

        md = html_to_markdown(html, base_url=base, image_sources=images, strict_image_sources=True)

        first_image = local_image_url(first)
        second_image = local_image_url(second)
        self.assertIn(first_image, md)
        self.assertIn(second_image, md)
        self.assertLess(md.index(first_image), md.index(second_image))
        self.assertIn(f"[![第一张照片]({first_image})](https://www.ustc.edu.cn/photo-info)", md)
        self.assertIn("第一段文字", md)
        self.assertIn("两张照片之间的文字", md)
        self.assertNotIn("未登记图片", md)
        self.assertIn("### 普通标题校徽", md)
        self.assertNotIn(local_image_url(icon), md)

    def test_normal_inline_heading_icon_stays_inline_heading_content(self) -> None:
        image = "https://www.ustc.edu.cn/__local/title-icon.jpg"
        html = '<h3>普通标题<img src="/__local/title-icon.jpg" alt="标题图标"></h3>'
        md = html_to_markdown(
            html,
            base_url="https://www.ustc.edu.cn/info/1364/2086.htm",
            image_sources={image_source_hash(image): image},
            strict_image_sources=True,
        )

        self.assertNotIn(local_image_url(image), md)
        self.assertIn("### 普通标题标题图标", md)

    def test_heading_text_survives_when_heading_also_wraps_paragraph_images(self) -> None:
        image = "https://www.ustc.edu.cn/__local/department-photo.jpg"
        html = """<h3>院系新闻<p>文字</p>
        <p><img src="/__local/department-photo.jpg" alt="活动照片"></p></h3>"""

        md = html_to_markdown(
            html,
            base_url="https://www.ustc.edu.cn/info/1364/2086.htm",
            image_sources={image_source_hash(image): image},
            strict_image_sources=True,
        )

        self.assertIn("### 院系新闻", md)
        self.assertIn("文字", md)
        self.assertIn(f"![活动照片]({local_image_url(image)})", md)

    def test_blocked_ueditor_attachment_icon_is_omitted_but_file_link_remains(self) -> None:
        base = "https://hsss.ustc.edu.cn/2022/0602/c20043a557332/page.htm"
        icon = "http://203.0.113.10:8081/UEditor/dialogs/attachment/fileTypeImages/icon_rar.gif"
        target = "https://gradschool.ustc.edu.cn/static/upload/article/ueditor/a.rar"
        html = (
            f'<p><span style="font-size: 18px;">附件：</span><img src="{icon}"> '
            f'<a href="{target}">B类项目招生资料-2022.rar</a></p>'
        )
        sources = {image_source_hash(icon): icon}

        self.assertFalse(image_source_urls(html, base_url=base))
        md = html_to_markdown(
            html,
            base_url=base,
            image_sources=sources,
            strict_image_sources=True,
        )

        self.assertNotIn(local_image_url(icon), md)
        self.assertIn("附件：", md)
        self.assertIn(f"[B类项目招生资料-2022.rar]({target})", md)

    def test_ueditor_attachment_icon_requires_the_exact_blocked_icon_shape(self) -> None:
        base = "https://hsss.ustc.edu.cn/2022/0602/c20043a557332/page.htm"
        blocked_icon = (
            "http://203.0.113.10:8081/UEditor/dialogs/attachment/fileTypeImages/icon_rar.gif"
        )
        cases = {
            "ordinary_image": (
                '<img src="/images/icon_rar.gif"> '
                '<a href="https://gradschool.ustc.edu.cn/forms/a.rar">A.rar</a>'
            ),
            "numeric_host_body_photo": (
                '<img src="http://203.0.113.10:8081/images/article-photo.jpg"> '
                '<a href="https://gradschool.ustc.edu.cn/forms/a.rar">A.rar</a>'
            ),
            "dns_host": (
                '<img src="https://images.example.edu:8081/UEditor/dialogs/attachment/fileTypeImages/icon_rar.gif"> '
                '<a href="https://gradschool.ustc.edu.cn/forms/a.rar">A.rar</a>'
            ),
            "default_port": (
                '<img src="http://203.0.113.10:80/UEditor/dialogs/attachment/fileTypeImages/icon_rar.gif"> '
                '<a href="https://gradschool.ustc.edu.cn/forms/a.rar">A.rar</a>'
            ),
            "mismatched_suffix": (
                f'<img src="{blocked_icon}"> '
                '<a href="https://gradschool.ustc.edu.cn/forms/a.pdf">A.pdf</a>'
            ),
            "nonadjacent_link": (
                f'<img src="{blocked_icon}"> 图注 '
                '<a href="https://gradschool.ustc.edu.cn/forms/a.rar">A.rar</a>'
            ),
            "caption_before_icon": (
                f'说明：<img src="{blocked_icon}"> '
                '<a href="https://gradschool.ustc.edu.cn/forms/a.rar">A.rar</a>'
            ),
            "rich_meaningful_prefix": (
                f'<span style="font-size: 18px;">相关资料：</span><img src="{blocked_icon}"> '
                '<a href="https://gradschool.ustc.edu.cn/forms/a.rar">A.rar</a>'
            ),
            "linked_prefix": (
                '<a href="https://hsss.ustc.edu.cn/more">附件：</a> '
                f'<img src="{blocked_icon}"> '
                '<a href="https://gradschool.ustc.edu.cn/forms/a.rar">A.rar</a>'
            ),
            "figure_caption": (
                f'<figure><p><img src="{blocked_icon}"> '
                '<a href="https://gradschool.ustc.edu.cn/forms/a.rar">A.rar</a>'
                "</p><figcaption>图注</figcaption></figure>"
            ),
            "authored_alt": (
                f'<img src="{blocked_icon}" alt="文件图标"> '
                '<a href="https://gradschool.ustc.edu.cn/forms/a.rar">A.rar</a>'
            ),
            "linked_icon": (
                f'<a href="https://gradschool.ustc.edu.cn/forms/a.rar"><img src="{blocked_icon}"></a>'
            ),
            "download_button": (
                f'<img src="{blocked_icon}"> '
                '<a download="a.rar" href="https://gradschool.ustc.edu.cn/forms/a.rar">A.rar</a>'
            ),
        }

        for name, fragment in cases.items():
            with self.subTest(name=name):
                html = f"<p>{fragment}</p>"
                expected = image_source_urls(html, base_url=base)
                self.assertEqual(len(expected), 1)
                md = html_to_markdown(
                    html,
                    base_url=base,
                    image_sources={image_source_hash(expected[0]): expected[0]},
                    strict_image_sources=True,
                )
                self.assertIn(local_image_url(expected[0]), md)

    def test_ueditor_icon_type_matches_its_document_extension_family(self) -> None:
        base = "https://careers.ustc.edu.cn/info/1/2.htm"
        for icon_type, suffix in (("doc", ".docx"), ("pdf", ".pdf"), ("xls", ".xlsx")):
            with self.subTest(icon_type=icon_type, suffix=suffix):
                icon = (
                    "http://203.0.113.10:8081/UEditor/dialogs/attachment/fileTypeImages/"
                    f"icon_{icon_type}.gif"
                )
                target = f"https://careers.ustc.edu.cn/files/form{suffix}"
                html = f'<p><img src="{icon}"> <a href="{target}">申请表{suffix}</a></p>'
                self.assertFalse(image_source_urls(html, base_url=base))
                md = html_to_markdown(
                    html,
                    base_url=base,
                    image_sources={image_source_hash(icon): icon},
                    strict_image_sources=True,
                )
                self.assertNotIn(local_image_url(icon), md)
                self.assertIn(f"[申请表{suffix}]({target})", md)

    def test_only_verified_vsb_poster_placeholder_pair_is_removed_in_tables(self) -> None:
        base = "https://www.ustc.edu.cn/info/1364/21951.htm"
        sources = [
            "https://www.ustc.edu.cn/__local/poster.jpg",
            "https://www.ustc.edu.cn/__local/real.jpg",
            "https://www.ustc.edu.cn/__local/valid-title.jpg",
            "https://www.ustc.edu.cn/__local/ordinary.jpg",
            "https://www.ustc.edu.cn/__local/malformed.jpg",
        ]
        images = {image_source_hash(url): url for url in sources}
        html = """<p>正文中的 undefined 应保留。</p><table><tr>
        <td><img src="/__local/poster.jpg" orisrc="/__local/original.jpg"
        vurl="/_vsl/abcdef/01234567/12345" vsbhref="vurl"
        alt="undefined" title="undefined"></td><td>图片说明</td>
        <td><img src="/__local/real.jpg" orisrc="/__local/real-original.jpg"
        vurl="/_vsl/abcdef/01234567/23456" vsbhref="vurl"
        alt="现场照片" title="校园活动"></td>
        <td><img src="/__local/valid-title.jpg" orisrc="/__local/valid-original.jpg"
        vurl="/_vsl/abcdef/01234567/34567" vsbhref="vurl"
        alt="Undefined" title="数学讲座"></td>
        <td><img src="/__local/ordinary.jpg" alt="undefined" title="undefined"></td>
        <td><img src="/__local/malformed.jpg" orisrc="/__local/original.jpg"
        vurl="https://[invalid" vsbhref="vurl" alt="undefined" title="undefined"></td>
        </tr></table>"""

        md = html_to_markdown(html, base_url=base, image_sources=images, strict_image_sources=True)
        poster = local_image_url(sources[0])
        real = local_image_url(sources[1])
        valid_title = local_image_url(sources[2])
        ordinary = local_image_url(sources[3])
        malformed = local_image_url(sources[4])

        self.assertIn(f"![]({poster})", md)
        self.assertNotIn(f"![undefined]({poster})", md)
        self.assertIn(f'![现场照片]({real} "校园活动")', md)
        self.assertIn(f'![Undefined]({valid_title} "数学讲座")', md)
        self.assertIn(f'![undefined]({ordinary} "undefined")', md)
        self.assertIn(f'![undefined]({malformed} "undefined")', md)
        self.assertIn("正文中的 undefined", md)
        self.assertIn("图片说明", md)
        self.assertIn("|", md)

    def test_vsb_upload_labels_remain_unless_raw_attributes_confirm_placeholders(self) -> None:
        base = "https://zsb.ustc.edu.cn/2024/0115/c35540a628386/page.htm"
        upload = "/_upload/article/images/ab/cd/photo.jpg"
        local = "/__local/photo.jpg"
        cases = (
            (upload, "", 'title="undefined"', ""),
            (upload, "?e=.jpg", "", ""),
            (local, "?e=.jpg", "", ""),
            (upload, "", "", "undefined"),
            (upload, "?e=.png", "", "undefined"),
            (upload, "?e=.mp4", "", "undefined"),
            (upload, "?e=.jpg&amp;e=.jpg", "", "undefined"),
            (upload, "?e=.jpg&amp;other=1", "", "undefined"),
            (upload, "?e=.jpg", 'title=""', "undefined"),
            (upload, "?e=.jpg", 'title="photo.jpg"', "undefined"),
            (upload, "?e=.jpg", 'data-src="/actual.jpg"', "undefined"),
            (f"https://zsb.ustc.edu.cn{upload}", "?e=.jpg", "", "undefined"),
        )
        for src, query, attrs, expected_alt in cases:
            with self.subTest(src=src, query=query, attrs=attrs):
                html = (
                    f'<img src="{src}" orisrc="/__local/original.jpg" '
                    f'vurl="/_vsl/photo{query}" vsbhref="vurl" alt="undefined" {attrs}>'
                )
                md = html_to_markdown(html, base_url=base)
                self.assertTrue(md.startswith(f"![{expected_alt}]("), md)
                if 'title="photo.jpg"' in attrs:
                    self.assertIn(' "photo.jpg")', md)
                if "data-src" in attrs:
                    self.assertIn("/actual.jpg)", md)

    def test_pdf_player_renders_attachment_link(self) -> None:
        html = (
            "<div class='wp_articlecontent'><p>"
            "<span id='第十八届全国大学生数学竞赛报名的通知-科大版.pdf' class='wp_pdf_player' "
            "pdfsrc='/_upload/article/files/fe/65/9d1f6318.pdf' "
            "sudyfile-attr=\"{'title':'第十八届全国大学生数学竞赛报名的通知-科大版.pdf'}\"></span>"
            "</p></div>"
        )
        md = html_to_markdown(
            html, base_url="https://math.ustc.edu.cn/2026/0901/c18650a751735/page.htm"
        )
        self.assertIn(
            "[附件: 第十八届全国大学生数学竞赛报名的通知-科大版.pdf]"
            "(https://math.ustc.edu.cn/_upload/article/files/fe/65/9d1f6318.pdf)",
            md,
        )

    def test_player_without_url_hint_uses_generic_label(self) -> None:
        html = "<div><p><div class='wp_video_player' sudy-wp-src='/v/a.mp4'></div></p></div>"
        md = html_to_markdown(html, base_url="https://x.ustc.edu.cn/info/1/2.htm")
        self.assertIn("[视频](https://x.ustc.edu.cn/v/a.mp4)", md)

    def test_vsb_pdf_image_data_script_becomes_images(self) -> None:
        html = (
            "<div class='v_news_content'><p style='text-indent: 0'>"
            "<script>var vsb_pdf_image_data = "
            '["/__local/0/13/5F/a.jpg","/__local/4/98/0F/b.jpg"];</script>'
            "</p></div>"
        )
        md = html_to_markdown(html, base_url="https://ef.ustc.edu.cn/info/1022/2374.htm")
        self.assertIn("![](https://ef.ustc.edu.cn/__local/0/13/5F/a.jpg)", md)
        self.assertIn("![](https://ef.ustc.edu.cn/__local/4/98/0F/b.jpg)", md)
        self.assertNotIn("vsb_pdf_image_data", md)

    def test_vsb_pdf_without_previews_preserves_its_position(self) -> None:
        html = """<div id="vsb_content"><p>说明</p><p><script>
            var vsb_pdf_image_data = [ ];
            showVsbpdfIframe('../report.PDF?year=2026', '100%', '600', vsb_pdf_image_data);
            </script></p><p><a href="/guide">指南</a></p></div>"""
        md = html_to_markdown(html, base_url="https://xcb.ustc.edu.cn/info/1041/20807.htm")
        self.assertEqual(
            md.split(),
            [
                "说明",
                "[附件](https://xcb.ustc.edu.cn/info/report.PDF?year=2026)",
                "[指南](https://xcb.ustc.edu.cn/guide)",
            ],
        )
        self.assertNotIn(
            "report.PDF",
            html_to_markdown(
                html.replace("[ ]", "['/page.jpg']"), base_url="https://xcb.ustc.edu.cn/"
            ),
        )

    def test_vsb_empty_viewer_rejects_unrelated_or_dynamic_targets(self) -> None:
        base = "https://xcb.ustc.edu.cn/info/1041/20807.htm"
        script = """<script>var vsb_pdf_image_data = [];
            showVsbpdfIframe("/a.pdf","100%","600",vsb_pdf_image_data);</script>"""
        for other in (
            script.replace("/a.pdf", "//other.example/a.pdf"),
            script.replace("/a.pdf", "https://user@xcb.ustc.edu.cn/a.pdf"),
            script.replace("/a.pdf", "javascript:open.pdf"),
            script.replace("/a.pdf", "/a.exe?name=a.pdf"),
            script.replace('"/a.pdf"', 'prefix + "/a.pdf"'),
            script.replace('"/a.pdf"', '"/a.pdf" + suffix'),
            script.replace("[]", "['missing']"),
            script.replace("showVsbpdfIframe", "example"),
            f'<a href="/old">{script}</a>',
        ):
            with self.subTest(other=other):
                self.assertNotIn(
                    "附件",
                    html_to_markdown(f'<div class="v_news_content">{other}</div>', base_url=base),
                )
        self.assertEqual(html_to_markdown(script, base_url=base), "")

    def test_escaped_fckeditor_tags_are_restored_when_frequent(self) -> None:
        html = (
            "<div class='wp_articlecontent'><p>交流会活动。</p>"
            "&lt;IMG border=0 src=&quot;/_upload/article/images/a.jpg&quot; /&gt;"
            "&lt;IMG border=0 src=&quot;/_upload/article/images/b.jpg&quot; /&gt;"
            "&lt;IMG border=0 src=&quot;/_upload/article/images/c.jpg&quot; /&gt;"
            "</div>"
        )
        md = html_to_markdown(
            html, base_url="http://www.nsrl.ustc.edu.cn/2014/0917/c10984a121342/page.htm"
        )
        # normalize_url upgrades ustc.edu.cn hosts to https (F3 dedup).
        self.assertIn("![](https://www.nsrl.ustc.edu.cn/_upload/article/images/a.jpg)", md)
        self.assertIn("![](https://www.nsrl.ustc.edu.cn/_upload/article/images/c.jpg)", md)
        self.assertNotIn("&lt;IMG", md)

    def test_unterminated_escaped_fckeditor_tags_are_restored(self) -> None:
        # The real 2014-era nsrl pages never wrote the closing ``&gt;``; the
        # escaped tag text runs straight into the enclosing paragraph end.
        html = (
            "<div class='wp_articlecontent'>"
            "<p style='text-align:center;'>&lt;IMG border=0 src=&quot;/_upload/a.jpg&quot; width=500</p>"
            "<p style='text-align:center;'>&lt;IMG border=0 src=&quot;/_upload/b.jpg&quot; width=500</p>"
            "<p style='text-align:center;'>&lt;IMG border=0 src=&quot;/_upload/c.jpg&quot; width=500</p>"
            "<p>参观结束。</p></div>"
        )
        md = html_to_markdown(
            html, base_url="http://www.nsrl.ustc.edu.cn/2014/0917/c10984a121342/page.htm"
        )
        # normalize_url upgrades ustc.edu.cn hosts to https (F3 dedup).
        self.assertIn("![](https://www.nsrl.ustc.edu.cn/_upload/a.jpg)", md)
        self.assertIn("![](https://www.nsrl.ustc.edu.cn/_upload/c.jpg)", md)
        self.assertIn("参观结束。", md)
        self.assertNotIn("&lt;IMG", md)

    def test_wcm_attribute_tail_after_image_is_removed(self) -> None:
        md = html_to_markdown(
            '<p><img src="/photo.jpg"> width=700 height=500 '
            '_fcksavedurl="/photo.jpg" OLDSRC="/source-photo.jpg"></p>'
            "<p>原有说明文字</p>",
            base_url="https://dept.example/news/",
        )
        self.assertEqual(
            md,
            "![](https://dept.example/photo.jpg)\n\n原有说明文字",
        )

    def test_wcm_marker_text_and_code_after_image_are_preserved(self) -> None:
        md = html_to_markdown(
            '<p><img src="/photo.jpg">图片说明：_fcksavedurl=此处为正文</p>'
            '<pre>width=700 _fcksavedurl="example" OLDSRC="example"</pre>',
            base_url="https://dept.example/news/",
        )
        self.assertIn(r"图片说明：\_fcksavedurl=此处为正文", md)
        self.assertIn("_fcksavedurl", md)
        self.assertIn("OLDSRC", md)
        self.assertIn("![](https://dept.example/photo.jpg)", md)

    def test_unmatched_wcm_marker_after_image_is_not_removed(self) -> None:
        md = html_to_markdown(
            '<p><img src="/photo.jpg"> OLDSRC="/different.jpg">照片说明</p>',
            base_url="https://dept.example/news/",
        )
        self.assertIn('OLDSRC="/different.jpg">照片说明', md)

    def test_wcm_attribute_tail_keeps_following_caption_and_image_link(self) -> None:
        md = html_to_markdown(
            '<a href="/detail"><img src="/photo.jpg"> width=700 '
            'height=500 _fcksavedurl="/photo.jpg" OLDSRC="/old.jpg">图注</a>',
            base_url="https://dept.example/news/",
        )
        self.assertEqual(
            md,
            "[![](https://dept.example/photo.jpg)图注](https://dept.example/detail)",
        )

    def test_wcm_migrated_photo_link_uses_the_registered_images_exact_source(self) -> None:
        name = "W020100930537900157133.jpg"
        path = f"/_upload/article/57/d1/3e/{'a' * 28}/{name}"
        saved = f"http://young.ustc.edu.cn/pic/{'a' * 32}/1285033992.jpg"
        source = f"https://dept.ustc.edu.cn{path}"
        base = "http://dept.ustc.edu.cn/2010/0930/c2377a21010/page.htm"
        for layout in ("", "<br/>"):
            with self.subTest(layout=layout):
                html = (
                    f'<p><a href="{name}" oldsrc="{path}" _fcksavedurl="{saved}" target="_blank">'
                    f'<img src="{path}" alt="颁奖现场"> width=400 _fcksavedurl="{saved}" '
                    f'OLDSRC="{path}">{layout}</a></p><p>仪式结束。</p>'
                )
                self.assertEqual(image_source_urls(html, base_url=base), (source,))
                md = html_to_markdown(
                    html,
                    base_url=base,
                    image_sources={image_source_hash(source): source},
                    strict_image_sources=True,
                )
                rendered = BeautifulSoup(MarkdownIt().render(md), "html.parser")
                self.assertEqual(rendered.a["href"], source)
                self.assertEqual(rendered.a.img["src"], local_image_url(source))
                self.assertEqual(rendered.a.img["alt"], "颁奖现场")
                self.assertEqual(rendered.a.get_text(strip=True), "")
                self.assertEqual(rendered.get_text(strip=True), "仪式结束。")
                # Source evidence fixes the link without inventing an archived image.
                unregistered = html_to_markdown(html, base_url=base)
                self.assertIn(f"[![颁奖现场]({source})]({source})", unregistered)

    def test_wcm_migrated_photo_link_keeps_captions_variants_and_unproven_targets(self) -> None:
        name = "W020100930537900157133.jpg"
        path = f"/_upload/article/57/d1/3e/{'a' * 28}/{name}"
        saved = f"http://young.ustc.edu.cn/pic/{'a' * 32}/1285033992.jpg"
        base = "https://dept.ustc.edu.cn/2010/news/"
        anchor = f'<a href="{name}" oldsrc="{path}" _fcksavedurl="{saved}" target="_blank">'
        image = f'<img src="{path}">'
        tail = f' width=400 _fcksavedurl="{saved}" OLDSRC="{path}">'
        fragment = anchor + image + tail + "<br/></a>"
        for label, html, destination in (
            ("caption suffix", fragment.replace("<br/>", "图注"), name),
            ("caption markup", fragment.replace("<br/>", "<strong>图注</strong>"), name),
            (
                "other rendition",
                fragment.replace(f'href="{name}"', f'href="large/{name}"'),
                f"large/{name}",
            ),
            (
                "query",
                fragment.replace(f'href="{name}"', f'href="{name}?size=large"'),
                f"{name}?size=large",
            ),
            # Normalization already drops fragments. The article-relative path remains intact.
            ("fragment", fragment.replace(f'href="{name}"', f'href="{name}#part"'), name),
            (
                "responsive image",
                fragment.replace(image, f'<img src="{path}" srcset="large.jpg 2x">'),
                name,
            ),
            (
                "distinct original",
                anchor + image + tail.replace("1285033992", "1285033997") + "</a>",
                name,
            ),
            (
                "different upload",
                anchor.replace(f'oldsrc="{path}"', f'oldsrc="/other/{name}"')
                + image
                + tail
                + "</a>",
                name,
            ),
            ("several images", fragment.replace("<br/>", '<img src="/other.jpg">'), name),
        ):
            with self.subTest(label=label):
                md = html_to_markdown(html, base_url=base)
                rendered = BeautifulSoup(MarkdownIt().render(md), "html.parser")
                self.assertEqual(rendered.a["href"], base + destination)
                self.assertIsNotNone(rendered.a.img)
                if label.startswith("caption"):
                    self.assertEqual(rendered.a.get_text(strip=True), "图注")

    def test_wcm_webpic_alias_matches_linked_image_basename(self) -> None:
        md = html_to_markdown(
            '<a href="/detail"><img src="/assets/photo.jpg"> '
            '_fcksavedurl="/webpic/W010/photo.jpg">图注</a>',
            base_url="https://dept.example/news/",
        )
        self.assertEqual(
            md,
            "[![](https://dept.example/assets/photo.jpg)图注](https://dept.example/detail)",
        )

    def test_wcm_upload_alias_after_line_break_is_removed_but_code_is_kept(self) -> None:
        md = html_to_markdown(
            '<a href="/detail"><img src="/assets/photo.jpg"><br>'
            '\xa0width=9 height=9 _fcksavedurl="/wcm/WCMV6/system/read_image.jsp?FileName=photo.jpg" '
            'OLDSRC="/_upload/article/9/9c/9/photo.jpg"></a>'
            '<pre>\xa0width=9 height=9 _fcksavedurl="/wcm/WCMV6/system/read_image.jsp?FileName=photo.jpg" '
            'OLDSRC="/_upload/article/9/9c/9/photo.jpg"></pre>',
            base_url="https://dept.example/news/",
        )
        self.assertEqual(md.count("read_image.jsp"), 1)
        self.assertIn("![](https://dept.example/assets/photo.jpg)", md)

    def test_wcm_attribute_tail_preserves_nested_entity_caption(self) -> None:
        md = html_to_markdown(
            '<img src="/photo.jpg">width=700 _fcksavedurl="/photo.jpg">A &amp;#39; B',
            base_url="https://dept.example/news/",
        )
        self.assertIn("A &#39; B", md)

    def test_paired_wcm_saved_url_tail_is_removed_for_the_linked_image(self) -> None:
        image = "/_upload/article/images/a/b/photo.jpg"
        html = (
            f'<a href="{image}"><img src="{image}">width=500 height=700 '
            f'OLDSRC="{image}"> _fcksavedurl="/webpic/W010/photo.jpg">'
            "A &amp;#39; B</a>"
        )
        md = html_to_markdown(html, base_url="https://dept.example/news/")
        self.assertEqual(
            md,
            "[![](https://dept.example/_upload/article/images/a/b/photo.jpg)"
            "A &#39; B](https://dept.example/_upload/article/images/a/b/photo.jpg)",
        )

    def test_paired_wcm_saved_url_tail_needs_matching_image_and_link_paths(self) -> None:
        md = html_to_markdown(
            '<a href="/full/photo.jpg"><img src="/thumb/photo.jpg">'
            'width=500 height=700 OLDSRC="/other/photo.jpg"> '
            '_fcksavedurl="/webpic/W010/different.jpg">说明</a>',
            base_url="https://dept.example/news/",
        )
        self.assertIn(r"\_fcksavedurl", md)
        self.assertIn("/webpic/W010/different.jpg", md)
        self.assertIn("说明", md)

    def test_paired_wcm_tail_preserves_other_targets_and_authored_captions(self) -> None:
        for target, suffix in [
            ("/other.jpg", ' _fcksavedurl="/webpic/photo.jpg">说明'),
            ("/photo.jpg", ' _fcksavedurl="/webpic/photo.jpg" alt="说明">'),
            ("/photo.jpg", ' 图注 _fcksavedurl="/webpic/photo.jpg">说明'),
            ("/photo.jpg", ' _fcksavedurl="/webpic/photo.jpg"说明'),
        ]:
            with self.subTest(target=target, suffix=suffix):
                md = html_to_markdown(
                    f'<a href="{target}"><img src="/photo.jpg"> OLDSRC="/photo.jpg">{suffix}</a>',
                    base_url="https://dept.example/",
                )
                self.assertIn(r"\_fcksavedurl", md)
                self.assertIn("说明", md)

    def test_recover_wcm_images_without_reinterpreting_captions(self) -> None:
        base = "https://campus.ustc.edu.cn/article/"
        path = "/_upload/article/images/ab/cd/a1/W001.jpg"
        other = "/_upload/article/images/ab/cd/b2/W002.png"
        tag = (
            '&lt;IMG border=0 src="' + path + '" width=500 height=380 '
            '_fcksavedurl="/wcm/WCMV6/system/read_image.jsp?FileName=001.jpg" '
            'OLDsrc="' + path + '"'
        )
        html = (
            f'<p><a href="show.htm">会议{tag} 点击下载</a></p>'
            f'<p>&lt;img alt="第二张" src="{other}" OLDsrc="{other}"图注 &amp;lt;示例&amp;gt;</p>'
        )
        photo, diagram = [f"https://campus.ustc.edu.cn{key}" for key in (path, other)]
        self.assertEqual(image_source_urls(html, base_url=base), (photo, diagram))
        md = html_to_markdown(
            html,
            base_url=base,
            image_sources={image_source_hash(url): url for url in (photo, diagram)},
            strict_image_sources=True,
        )
        self.assertIn(f"[会议![]({local_image_url(photo)}) 点击下载]({base}show.htm)", md)
        self.assertIn(f"![第二张]({local_image_url(diagram)})图注 &lt;示例&gt;", md)
        self.assertNotIn("OLDsrc", md)
        self.assertNotIn("read_image.jsp", md)
        limited = html_to_markdown(html, base_url=base, image_sources={}, strict_image_sources=True)
        self.assertNotIn("![", limited)
        self.assertIn("图注", limited)

    def test_migrated_wcm_image_keeps_the_current_host(self) -> None:
        path = "/_upload/article/images/ab/cd/a1/W001.jpg"
        src = "https://physics.ustc.edu.cn" + path
        html = (
            f"<p>&lt;img width=500 src={src} border=0 oldsrc={path} "
            "_fcksavedurl=http://physics.ustc.edu.cn/upload_files/article/1.jpg p= </p>"
        )
        base = "https://mphy.ustc.edu.cn/"
        self.assertEqual(image_source_urls(html, base_url=base), (src,))
        self.assertEqual(html_to_markdown(html, base_url=base), f"![]({src})")

    def test_isolated_image_examples_and_unrelated_markup_stay_literal(self) -> None:
        base = "https://campus.ustc.edu.cn/"
        path = "/_upload/article/images/ab/cd/a1/W001.jpg"
        fragment = f'&lt;IMG src="{path}" OLDsrc="{path}"'
        for example in [
            f"<pre>{fragment}</pre>",
            f"<code>{fragment}</code>",
            f"<p>示例 {fragment}&gt;</p>",
            '<p>&lt;img src="/images/a.jpg" oldsrc="/images/a.jpg"</p>',
            f'<p>&lt;img src="/other.jpg" oldsrc="{path}"</p>',
            f'<p>&lt;img src="https://example.org{path}" oldsrc="{path}"</p>',
            f'<p>&lt;img data-src="{path}" oldsrc="{path}"</p>',
            f'<p>&lt;img src="{path}" title="OLDsrc" alt="示例"</p>',
        ]:
            with self.subTest(example=example):
                self.assertEqual(image_source_urls(example, base_url=base), ())
                self.assertNotIn("![", html_to_markdown(example, base_url=base))

    def test_isolated_escaped_tag_is_left_alone(self) -> None:
        html = (
            "<div><p>写法示例:&lt;img src=&quot;x.png&quot;&gt; 是图片标签。</p>"
            "<p>正文内容保持不变。</p></div>"
        )
        md = html_to_markdown(html, base_url="https://x.ustc.edu.cn/info/1/2.htm")
        self.assertIn('<img src="x.png">', md)
        self.assertNotIn("![", md)
        self.assertIn("正文内容保持不变。", md)

    def test_noise_elements_are_removed(self) -> None:
        html = (
            "<div class='wl-con wl-detail'>"
            "<div class='wl-post'><i></i>2026-04-26<i></i>访问次数：<span class='WP_VisitCount' "
            "url='/_visitcountdisplay?articleId=741222'>14</span>次</div>"
            "<div class='wp_articlecontent'><p>正文内容。</p></div>"
            "<p class='text-center'>2026-07-06 |  查看: <span class='WP_VisitCount'>15</span></p>"
            "<div class='social-share'><span class='share_tt'>分享至:</span></div>"
            "</div>"
        )
        md = html_to_markdown(
            html, base_url="https://nsti.ustc.edu.cn/2026/0520/c13715a741222/page.htm"
        )
        self.assertIn("正文内容。", md)
        self.assertNotIn("访问次数", md)
        self.assertNotIn("查看", md)
        self.assertNotIn("分享至", md)

    def test_smile_metadata_bar_is_removed(self) -> None:
        html = (
            "<div class='central_text'>"
            "<span class='weix_time'><span>发布时间：2026-05-28</span><span>发布来源：</span></span>"
            "<div class='center_txt'><p>心理嘉年华活动正文。</p></div>"
            "</div>"
        )
        md = html_to_markdown(html, base_url="http://smile.ustc.edu.cn/index/info/5017")
        self.assertIn("心理嘉年华活动正文。", md)
        self.assertNotIn("发布时间", md)
        self.assertNotIn("发布来源", md)

    def test_joomla_pager_and_friend_links_are_removed(self) -> None:
        html = (
            "<div class='item-page'><p>通知正文。</p>"
            "<ul class='pager pagenav'><li class='next'>"
            "<a href='/index.php/newslists/news/116-x' rel='next'>下页 <span></span></a>"
            "</li></ul>"
            "<p class='linkstitle'>友情链接</p>"
            "<p class='bottomlinks'><a href='http://www.ahedu.gov.cn/'>安徽教育网</a></p>"
            "</div>"
        )
        md = html_to_markdown(
            html,
            base_url="https://utfd.ustc.edu.cn/index.php/newslists/news/117-2025-05-27-03-06-47",
        )
        self.assertIn("通知正文。", md)
        self.assertNotIn("下页", md)
        self.assertNotIn("友情链接", md)
        self.assertNotIn("安徽教育网", md)

    def test_empty_headings_are_dropped(self) -> None:
        html = (
            "<div class='infobox'><h2 class='arti_title'></h2>"
            "<div class='wp_articlecontent'><p>正文内容。</p></div></div>"
        )
        md = html_to_markdown(html, base_url="https://lab.ustc.edu.cn/info/1/2.htm")
        self.assertEqual(md, "正文内容。")

    def test_heading_with_text_or_image_is_kept(self) -> None:
        html = (
            "<div><h2>真实小节标题</h2><p>内容一。</p>"
            "<h3><img src='/a.jpg' alt='海报'></h3><p>内容二。</p></div>"
        )
        md = html_to_markdown(html, base_url="https://x.ustc.edu.cn/info/1/2.htm")
        self.assertIn("## 真实小节标题", md)
        self.assertIn("![海报](https://x.ustc.edu.cn/a.jpg)", md)


if __name__ == "__main__":
    unittest.main()
