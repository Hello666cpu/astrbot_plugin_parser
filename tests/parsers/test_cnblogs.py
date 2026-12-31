"""Exercise CNBlogs article parsing."""

from datetime import datetime, timedelta, timezone
from unittest.mock import call
from urllib.parse import parse_qs, urlsplit

import pytest
from bs4 import BeautifulSoup
from curl_cffi.requests import RequestsError

from data.plugins.astrbot_plugin_parser.core.exception import (
    ContentUnavailableError,
    VerificationRequiredError,
)
from data.plugins.astrbot_plugin_parser.core.models import (
    ImageContent,
    MarkdownContent,
)
from data.plugins.astrbot_plugin_parser.core.parsers import CNBlogsParser
from data.plugins.astrbot_plugin_parser.core.web_controller import WebItem
from data.plugins.astrbot_plugin_parser.tests.parsers.cases import (
    CASES,
    body_text,
)

pytestmark = pytest.mark.usefixtures("curl_http_bridge")


@pytest.mark.asyncio
async def test_keep_code_and_inline_image_order(make_parser, http, body_response):
    parser = make_parser(CNBlogsParser)
    url = "https://www.cnblogs.com/ada/p/12345.html"
    http.get.side_effect = [
        body_response(
            '<h1 id="cb_post_title_url">Article</h1><div id="cnblogs_post_body">'
            '<pre>  code\n    indented\n```\nmore code</pre><img src="//img2024.cnblogs.com/p.png">'
            '<p><a href="https://example.com/reference)?mode=full&amp;copy;">'
            "After</a></p></div><aside>Unrelated</aside>"
        )
    ]
    result = await parser.parse(*parser.search_url(url))

    assert result.title == "Article"
    assert body_text(result) == (
        "````\n  code\n    indented\n```\nmore code\n````\n"
        "[After](<https://example.com/reference)?mode=full&amp;copy;>)"
    )
    assert [type(item) for item in result.contents] == [
        MarkdownContent,
        ImageContent,
        MarkdownContent,
    ]
    preview = WebItem.from_content(result.contents[-1]).to_payload()
    link = BeautifulSoup(preview["html"], "html.parser").find("a")
    assert link is not None
    assert link["href"] == "https://example.com/reference)?mode=full&copy;"
    http.request.assert_not_called()


@pytest.mark.asyncio
async def test_preserve_table_columns_and_order(make_parser, http, body_response):
    parser = make_parser(CNBlogsParser)
    http.get.side_effect = [
        body_response(
            '<h1 id="cb_post_title_url">Article</h1><div id="cnblogs_post_body">'
            "<p>Before</p><table><thead><tr><th>Option</th><th>Notes</th></tr></thead>"
            "<tbody><tr><td>A | B</td><td><strong>x</strong>&lt;y<br>Next</td></tr>"
            "<tr><td>Default</td><td></td></tr></tbody></table>"
            "<pre>sample()</pre><p>After</p></div>"
        )
    ]
    result = await parser.parse(*parser.search_url(CASES["cnblogs"]["video"].url))

    (body,) = result.contents
    assert isinstance(body, MarkdownContent)
    assert body.text == (
        "Before\n\n| Option | Notes |\n| --- | --- |\n"
        r"| A \| B | **x**\<y Next |"
        "\n| Default |  |\n\n"
        "```\nsample()\n```\n\nAfter"
    )


@pytest.mark.asyncio
async def test_cnblogs_keeps_heading_levels_and_bold_in_preview(
    make_parser, http, body_response
):
    parser = make_parser(CNBlogsParser)
    http.get.side_effect = [
        body_response(
            '<h1 id="cb_post_title_url">Article</h1><div id="cnblogs_post_body">'
            '<h2 id="intro">Optimizers</h2><h3>1. Momentum</h3>'
            "<p>Use <strong>moving <span>averages</span></strong> and"
            "<b> gradient accumulation </b>where needed.</p>"
            "</div>"
        )
    ]
    result = await parser.parse(*parser.search_url(CASES["cnblogs"]["formula"].url))

    (body,) = result.contents
    assert isinstance(body, MarkdownContent)
    payload = WebItem.from_content(body).to_payload()
    preview = BeautifulSoup(payload["html"], "html.parser")
    assert [(tag.name, tag.get_text()) for tag in preview.find_all(["h2", "h3"])] == [
        ("h2", "Optimizers"),
        ("h3", "1. Momentum"),
    ]
    assert [tag.get_text() for tag in preview.find_all("strong")] == [
        "moving averages",
        "gradient accumulation",
    ]
    assert (
        preview.p.get_text()
        == "Use moving averages and gradient accumulation where needed."
    )


@pytest.mark.asyncio
async def test_cnblogs_preserves_formula_modes_and_code_language(
    make_parser, http, body_response
):
    parser = make_parser(CNBlogsParser)
    http.get.side_effect = [
        body_response(
            '<h1 id="cb_post_title_url">Article</h1><div id="cnblogs_post_body">'
            r'<p>Before <span class="math inline">\(z_i\)</span> after.</p>'
            "<p>New paragraph.</p>"
            '<div class="math display">'
            r"\[L = -\sum_{i=1}^{K} y_i \log \hat{y}_i"
            "\n" + r"\]" + "</div>"
            '<pre><code class="language-python">if a &lt; b:<br>    print(a)\n</code></pre>'
            "</div>"
        )
    ]
    url = CASES["cnblogs"]["formula"].url
    result = await parser.parse(*parser.search_url(url))

    (body,) = result.contents
    assert isinstance(body, MarkdownContent)
    assert body.text == (
        r"Before ` \(z_i\) ` after."
        "\n\nNew paragraph.\n\n"
        r"    \[L = -\sum_{i=1}^{K} y_i \log \hat{y}_i"
        "\n"
        r"    \]"
        "\n\n```python\nif a < b:\n    print(a)\n```"
    )


@pytest.mark.asyncio
async def test_cnblogs_keeps_direct_videos_in_article_order(
    make_parser, http, body_response, downloader
):
    parser = make_parser(CNBlogsParser)
    webm_url = "https://gitee.com/ada/book/raw/master/assets/demo.webm"
    mp4_url = "https://www.cnblogs.com/assets/demo.mp4"
    http.get.side_effect = [
        body_response(
            '<h1 id="cb_post_title_url">Article</h1><div id="cnblogs_post_body">'
            "<p>Before</p><video>"
            '<source src="https://gitee.com.example.invalid/other.webm">'
            f'<source src="{webm_url}" type="video/webm">'
            '</video><p>Between</p><video src="/assets/demo.mp4"></video>'
            "<p>After</p></div>"
        )
    ]
    url = CASES["cnblogs"]["video"].url
    result = await parser.parse(*parser.search_url(url))

    before, webm, between, mp4, after = result.contents
    assert [before.text, between.text, after.text] == ["Before", "Between", "After"]
    assert webm.source.format is mp4.source.format is None
    assert downloader.download.call_args_list == [
        call(webm_url, default_suffix=".webm", headers={"Referer": result.url}),
        call(mp4_url, default_suffix=".mp4", headers={"Referer": result.url}),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("feed_available", [True, False])
async def test_cnblogs_uses_matching_public_feed_avatar(
    make_parser, http, body_response, downloader, feed_available
):
    parser = make_parser(CNBlogsParser)
    article = body_response(
        '<h1 id="cb_post_title_url">Article</h1><div id="cnblogs_post_body">Body</div>'
        '<div id="post_detail"><p class="postDesc">'
        '<a href="https://www.cnblogs.com/ada">Ada</a></p></div>'
    )
    avatar = "https://pic.cnblogs.com/face/ada.jpg"
    if feed_available:
        http.get.side_effect = [
            article,
            body_response(
                '<article class="post-item">'
                '<a class="post-item-author" href="https://www.cnblogs.com/other">Ada</a>'
                '<img class="avatar" src="https://pic.cnblogs.com/face/other.jpg">'
                "</article>"
            ),
            body_response(
                '<article class="post-item">'
                '<a class="post-item-author" href="https://www.cnblogs.com/ada/">Ada</a>'
                f'<img class="avatar" src="{avatar}">'
                "</article>"
            ),
        ]
    else:
        http.get.side_effect = [article, TimeoutError()]
    url = "https://www.cnblogs.com/ada/p/12345"
    result = await parser.parse(*parser.search_url(url))

    assert body_text(result) == "Body"
    assert result.author and result.author.name == "Ada"
    if feed_available:
        assert result.author.avatar is downloader.download.return_value
        downloader.download.assert_called_once_with(
            avatar, default_suffix=".jpg", headers={"Referer": result.url}
        )
    else:
        assert result.author.avatar is None
        downloader.download.assert_not_called()


@pytest.mark.asyncio
async def test_cnblogs_search_parses_candidates_and_filters_non_articles(
    make_parser, http, body_response
):
    parser = make_parser(
        CNBlogsParser,
        cookies="zzk-captcha=verified-token; account_session=mysession",
    )
    search_html = """
    <div id="searchInfo">找到相关内容 1014088 篇</div>
    <div id="searchResult"><div class="forflow">
      <div class="searchItem">
        <h3 class="searchItemTitle"><a href="https://www.cnblogs.com/happyframework/p/3255962.html"><strong>Python</strong>：<strong>Python</strong>学习总结 - 幸福框架</a></h3>
        <span class="searchCon">弱类型允许不安全的类型转换，<strong>Python</strong>和Ruby是强类型的。</span>
        <div class="searchItemInfo">
          <span class="searchItemInfo-userName"><a href="https://www.cnblogs.com/happyframework/">幸福框架</a></span>
          <span class="searchItemInfo-publishDate">2013-08-15</span>
          <span class="searchItemInfo-good">推荐(96)</span>
          <span class="searchItemInfo-comments">评论(59)</span>
          <span class="searchItemInfo-views">浏览(81632)</span>
        </div>
      </div>
      <div class="searchItem">
        <h3 class="searchItemTitle"><a href="https://www.cnblogs.com/linhaifeng/articles/7133167.html">Python入门 - linhaifeng</a></h3>
        <span class="searchCon">Python入门摘要</span>
        <div class="searchItemInfo">
          <span class="searchItemInfo-userName"><a href="https://www.cnblogs.com/linhaifeng/">linhaifeng</a></span>
          <span class="searchItemInfo-publishDate">2017-07-07</span>
          <span class="searchItemInfo-good">推荐(50)</span>
          <span class="searchItemInfo-comments">评论(37)</span>
          <span class="searchItemInfo-views">浏览(75468)</span>
        </div>
      </div>
      <div class="searchItem">
        <h3 class="searchItemTitle"><a href="https://www.cnblogs.com/huxi/archive/2010/06/26/1765808.html">Python线程指南</a></h3>
        <span class="searchCon">本文介绍Python线程。</span>
        <div class="searchItemInfo">
          <span class="searchItemInfo-userName"><a href="https://www.cnblogs.com/huxi/">astralwind</a></span>
          <span class="searchItemInfo-publishDate">2010-06-26</span>
          <span class="searchItemInfo-good">推荐(67)</span>
          <span class="searchItemInfo-comments">评论(31)</span>
          <span class="searchItemInfo-views">浏览(106747)</span>
        </div>
      </div>
      <div class="searchItem">
        <h3 class="searchItemTitle"><a href="https://www.cnblogs.com/voidking/p/python-crawler-base.html">Python爬虫基础</a></h3>
        <span class="searchCon">Python爬虫基础摘要</span>
        <div class="searchItemInfo">
          <span class="searchItemInfo-userName"><a href="https://www.cnblogs.com/voidking/">VoidKing</a></span>
          <span class="searchItemInfo-publishDate">2017-01-22</span>
        </div>
      </div>
      <div class="searchItem">
        <h3 class="searchItemTitle"><a href="https://www.cnblogs.com/happyframework/p/3255962.html">重复结果</a></h3>
      </div>
      <div class="searchItem">
        <h3 class="searchItemTitle"><a href="https://example.com/other/p/123.html">站外结果</a></h3>
      </div>
    </div></div>
    """
    http.get.side_effect = [body_response(search_html)]

    results = await parser.search("Python", page=2, count=3)

    assert len(results) == 4
    first, second, third, fourth = results
    assert first.source_id == "3255962"
    assert first.url == "https://www.cnblogs.com/happyframework/p/3255962.html"
    assert first.title == "Python：Python学习总结 - 幸福框架"
    assert first.summary == "弱类型允许不安全的类型转换，Python和Ruby是强类型的。"
    assert first.author and first.author.name == "幸福框架"
    assert first.author.profile_url == "https://www.cnblogs.com/happyframework/"
    assert first.timestamp == int(
        datetime(2013, 8, 15, tzinfo=timezone(timedelta(hours=8))).timestamp()
    )
    assert (first.like_count, first.comment_count, first.view_count) == (
        96,
        59,
        81632,
    )
    assert first.contents is None

    assert second.source_id == "7133167"
    assert second.url == "https://www.cnblogs.com/linhaifeng/articles/7133167.html"
    assert third.source_id == "1765808"
    assert third.url == (
        "https://www.cnblogs.com/huxi/archive/2010/06/26/1765808.html"
    )
    assert fourth.source_id == "python-crawler-base"
    assert fourth.url == (
        "https://www.cnblogs.com/voidking/p/python-crawler-base.html"
    )
    assert fourth.author and fourth.author.name == "VoidKing"
    assert (fourth.like_count, fourth.comment_count, fourth.view_count) == (
        None,
        None,
        None,
    )

    request = http.get.call_args
    request_url = request.args[0]
    assert urlsplit(request_url).path == "/s/blogpost"
    assert parse_qs(urlsplit(request_url).query) == {
        "Keywords": ["Python"],
        "pageindex": ["2"],
    }
    headers = request.kwargs["headers"]
    assert headers["Cookie"] == "zzk-captcha=verified-token"
    assert "account_session" not in headers["Cookie"]


@pytest.mark.asyncio
async def test_cnblogs_search_allows_empty_result_and_skips_disabled_count(
    make_parser, http, body_response
):
    parser = make_parser(CNBlogsParser)
    empty_page = (
        '<div id="searchInfo">找到相关内容 0 篇</div>'
        '<div id="searchResult"><div class="forflow"></div></div>'
    )
    http.get.side_effect = [body_response(empty_page)]

    assert await parser.search("no-such-term") == []
    assert await parser.search("no-such-term", count=0) == []
    assert await parser.search("   ") == []
    assert http.get.call_count == 1


@pytest.mark.asyncio
async def test_cnblogs_search_falls_back_to_site_index_when_challenged(
    make_parser, http, body_response
):
    parser = make_parser(CNBlogsParser)
    challenge = body_response(
        '<div id="searchResult"><p>请完成人机验证</p>'
        '<button id="captcha-button">验证</button></div>'
    )
    fallback_html = """
    <html><head><title>site:cnblogs.com python_360搜索</title></head>
    <body><ul>
      <li class="res-list">
        <h3 class="res-title"><a data-mdurl="https://www.cnblogs.com/vamei/archive/2013/02/06/2892628.html">Python 简史 - Vamei - 博客园</a></h3>
        <span class="res-list-summary">Python 是一门解释型语言。</span>
        <p>发贴时间：2013年2月6日</p>
      </li>
      <li class="res-list">
        <h3 class="res-title"><a data-mdurl="https://www.cnblogs.com/linhaifeng/articles/7133167">Python 入门 - linhaifeng - 博客园</a></h3>
        <span class="res-desc">Python 入门摘要。</span>
      </li>
      <li class="res-list">
        <h3 class="res-title"><a data-mdurl="https://www.cnblogs.com/zknublx/category/878729.html">分类页</a></h3>
      </li>
      <li class="res-list">
        <h3 class="res-title"><a href="https://www.so.com/link?m=redirect">跳转地址</a></h3>
      </li>
      <li class="res-list">
        <h3 class="res-title"><a data-mdurl="https://www.cnblogs.com/vamei/archive/2013/02/06/2892628.html">重复结果</a></h3>
      </li>
    </ul></body></html>
    """
    http.get.side_effect = (
        [challenge] * parser.NO_COOKIE_FETCH_ATTEMPTS
        + [body_response(fallback_html)]
    )

    results = await parser.search("python", page=2, count=3)

    assert len(results) == 2
    first, second = results
    assert first.url == (
        "https://www.cnblogs.com/vamei/archive/2013/02/06/2892628.html"
    )
    assert first.source_id == "2892628"
    assert first.title == "Python 简史 - Vamei - 博客园"
    assert first.summary == "Python 是一门解释型语言。"
    assert first.author and first.author.name == "Vamei"
    assert first.author.profile_url == "https://www.cnblogs.com/vamei/"
    assert first.timestamp == int(
        datetime(2013, 2, 6, tzinfo=timezone(timedelta(hours=8))).timestamp()
    )
    assert second.url == "https://www.cnblogs.com/linhaifeng/articles/7133167.html"
    assert second.author and second.author.name == "linhaifeng"

    assert http.get.call_count == parser.NO_COOKIE_FETCH_ATTEMPTS + 1
    official_request = http.get.call_args_list[0]
    assert official_request.args[0].startswith(
        "https://zzkx.cnblogs.com/s/blogpost?"
    )
    assert "impersonate" in official_request.kwargs
    assert "allow_redirects" in official_request.kwargs
    fallback_request = http.get.call_args_list[-1]
    fallback_url = urlsplit(fallback_request.args[0])
    assert fallback_url.netloc == "www.so.com"
    assert parse_qs(fallback_url.query) == {
        "q": ["site:cnblogs.com python"],
        "pn": ["2"],
    }
    assert "Cookie" not in fallback_request.kwargs["headers"]


@pytest.mark.asyncio
async def test_cnblogs_search_requires_verification_cookie_when_both_challenged(
    make_parser, http, body_response
):
    parser = make_parser(CNBlogsParser)
    challenge = body_response(
        '<div id="searchResult"><p>请完成人机验证</p>'
        '<button id="captcha-button">验证</button></div>'
    )
    fallback_challenge = body_response(
        "<html><title>安全验证</title>请输入验证码</html>"
    )
    http.get.side_effect = (
        [challenge] * parser.NO_COOKIE_FETCH_ATTEMPTS
        + [fallback_challenge] * parser.MAX_FETCH_ATTEMPTS
    )

    with pytest.raises(VerificationRequiredError, match="zzk-captcha"):
        await parser.search("python")


@pytest.mark.asyncio
async def test_cnblogs_search_reports_unavailable_and_invalid_pages(
    make_parser, http, body_response
):
    parser = make_parser(CNBlogsParser)
    http.get.side_effect = [
        RequestsError("timeout")
    ] * parser.NO_COOKIE_FETCH_ATTEMPTS
    with pytest.raises(ContentUnavailableError, match="搜索暂不可用"):
        await parser.search("python")

    http.get.side_effect = [body_response("<html><body>unexpected</body></html>")]
    with pytest.raises(ContentUnavailableError, match="页面无效"):
        await parser.search("python")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url",
    [
        "https://www.cnblogs.com/linhaifeng/articles/7133167.html",
        "https://www.cnblogs.com/huxi/archive/2010/06/26/1765808.html",
        "https://www.cnblogs.com/voidking/p/python-crawler-base.html",
    ],
)
async def test_cnblogs_parses_search_result_canonical_urls(
    make_parser, http, body_response, url
):
    parser = make_parser(CNBlogsParser)
    http.get.side_effect = [
        body_response(
            '<h1 id="cb_post_title_url">Article</h1>'
            '<div id="cnblogs_post_body"><p>Body</p></div>'
        )
    ]

    result = await parser.parse(*parser.search_url(url))

    assert result.title == "Article"
    assert body_text(result) == "Body"
    assert http.get.call_args.args[0] == url

