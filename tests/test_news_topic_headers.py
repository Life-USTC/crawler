import pytest

from ustc_crawler.extract import extract_page

URL = "https://news.ustc.edu.cn/topic/info/1017/1147.htm"
TITLE = "材料学院举办学术交流活动"
HEADER = """
<div class="art-tit cont-tit wow">
  <h3>材料学院举办学术交流活动</h3>
  <p><span>作者：</span><span>来源：学院</span><span>阅读次数：</span>
  <span>日期：2024-04-17</span></p>
</div>"""
BODY = """
<div class="art-body">
  <div class="v_news_content">
    <p>学校于2024年4月16日举办了学术交流活动，教师和学生参加了本次活动。</p>
    <p>活动日期：2024-04-16</p>
    <p>学院将在2024年5月举办下一次交流活动，具体安排另行通知。</p>
  </div>
</div>"""


def parse(header=HEADER, *, body=BODY, meta="", url=URL, source="news", title=TITLE):
    html = f"""
    <html><head><title>{title}-专题学习</title>{meta}</head>
    <body><div><h3>学习动态</h3></div>{header}{body}</body></html>
    """
    return extract_page(url, html, "text/html", source)


@pytest.mark.parametrize("label", ["日期：", "发布日期：", "发布时间："])
def test_news_topic_header_metadata(label):
    page = parse(HEADER.replace("日期：", label))
    assert page.article
    assert page.title == page.article.title == TITLE
    assert page.explicit_published_at == page.article.published_at == "2024-04-17"
    assert "活动日期：2024-04-16" in page.article.body_markdown
    assert "阅读次数" not in page.article.body_text


def test_topic_title_outranks_heading_in_body():
    intro = "全校师生参加了本次交流活动，并就相关研究开展了深入讨论。"
    page = parse(body=BODY.replace("<p>学校", f"<h1>{intro}</h1><p>学校"))
    assert page.article and page.article.title == TITLE
    assert intro in page.article.body_text


@pytest.mark.parametrize(
    "header",
    [
        HEADER.replace("日期：", "活动日期："),
        HEADER.replace("日期：", "更新日期："),
        HEADER.replace("2024-04-17", "2024-02-31"),
        HEADER.replace("2024-04-17", "2024-04-17 至 2024-04-19"),
        HEADER.replace("<span>日期", "<span hidden>日期"),
        HEADER.replace("2024-04-17", "<b hidden>2024-04-17</b>"),
        HEADER.replace("<h3>", "<h3 hidden>"),
        HEADER.replace("<div ", "<div hidden "),
        HEADER.replace("</p>", "<span>日期：2024-04-18</span></p>"),
        HEADER + HEADER,
    ],
)
def test_ambiguous_or_irrelevant_header_is_not_a_publication_date(header):
    assert not parse(header).explicit_published_at


@pytest.mark.parametrize(
    "options",
    [
        {"url": "https://news.ustc.edu.cn/topic/list.htm"},
        {"url": "https://other.ustc.edu.cn/topic/info/1017/1147.htm"},
        {"source": "other"},
        {"title": "另一则消息"},
        {"body": BODY.replace("art-body", "related")},
    ],
)
def test_topic_header_requires_article_context(options):
    assert not parse(**options).explicit_published_at


def test_structured_date_takes_priority_over_topic_header():
    page = parse(meta='<meta property="article:published_time" content="2024-04-13">')
    assert page.article
    assert page.explicit_published_at == page.article.published_at == "2024-04-13"


def test_topic_lead_inside_invalid_heading_remains_a_paragraph():
    lead = "附属医院举行党委理论学习中心组集中学习会，院领导和各部门负责人参加。"
    text = f'<h1><p class="vsbcontent_start">{lead}</p></h1>'
    page = parse(body=BODY.replace("<p>学校", f"{text}<p>学校"))
    assert page.article and page.article.title == TITLE
    assert lead not in page.article.category
    assert page.article.body_markdown.startswith(lead)
    assert page.article.body_text.count(lead) == 1


def test_topic_header_keeps_real_section_heading_and_ignores_bom():
    page = parse(
        header=HEADER.replace("<h3>", "<h3>\ufeff"),
        body=BODY.replace("<p>学校", "<h1>开幕式</h1><p>学校"),
    )
    assert page.article and page.article.title == TITLE
    assert "# 开幕式" in page.article.body_markdown


def test_topic_repeated_headline_still_removed():
    headline = f'<h1><p class="vsbcontent_start">{TITLE}</p></h1>'
    page = parse(body=BODY.replace("<p>学校", f"{headline}<p>学校"))
    assert page.article and page.article.title == TITLE
    assert TITLE not in page.article.body_markdown
    assert page.article.body_markdown.startswith("学校于")
