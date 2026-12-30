"""Exercise Linux DO community posts."""

import json

import pytest
from curl_cffi.requests import RequestsError

from data.plugins.astrbot_plugin_parser.core.exception import (
    ContentUnavailableError,
    LoginRequiredError,
    VerificationRequiredError,
)
from data.plugins.astrbot_plugin_parser.core.models import (
    ImageContent,
    MarkdownContent,
)
from data.plugins.astrbot_plugin_parser.core.parsers import LinuxDoParser
from data.plugins.astrbot_plugin_parser.tests.parsers.cases import CASES, body_text

pytestmark = pytest.mark.usefixtures("curl_http_bridge")


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [0, 1])
async def test_linuxdo_selects_main_post_and_scopes_cookie(
    make_parser, http, body_response, downloader, limit
):
    parser = make_parser(LinuxDoParser, cookies="_t=test-session")
    parser.cfg.collection.max_comments = limit
    url = CASES["linuxdo"]["topic"].url
    topic_id = int(url.rsplit("/", 1)[-1])
    http.get.side_effect = [
        body_response(
            json.dumps(
                {
                    "id": topic_id,
                    "title": "Discourse topic",
                    "posts_count": 5,
                    "post_stream": {
                        "posts": [
                            {
                                "post_number": 2,
                                "cooked": '<p><a href="/guides/reply">Reply</a></p>',
                                "username": "Reader",
                                "avatar_template": (
                                    "//cdn.ldstatic.com/user_avatar/linux.do/reader/{size}/2_2.png"
                                ),
                            },
                            {
                                "post_number": 1,
                                "created_at": "2026-01-01T00:00:00Z",
                                "display_username": "Member",
                                "avatar_template": (
                                    "/user_avatar/linux.do/member/{size}/1_2.png"
                                ),
                                "cooked": (
                                    '<p><a href="#reply">Main post</a></p>'
                                    '<pre><code class="language-python">'
                                    "    print(42)</code></pre>"
                                    '<img src="/uploads/image.jpg">'
                                ),
                            },
                            {
                                "post_number": 3,
                                "cooked": "<p>Another reply</p>",
                                "avatar_template": "https://example.com/avatar/{size}.png",
                            },
                        ]
                    },
                }
            )
        )
    ]

    result = await parser.parse(*parser.search_url(f"https://linux.do/t/{topic_id}/42"))

    assert result.url == url
    assert result.author and result.author.name == "Member"
    assert result.timestamp == 1767225600
    assert isinstance(result.contents[0], MarkdownContent)
    assert body_text(result) == (
        f"[Main post]({url}#reply)\n\n```python\n    print(42)\n```"
    )
    assert isinstance(result.contents[1], ImageContent)
    assert result.comment_count == 4
    assert [item.text for item in result.comments] == ["Reply", "Another reply"]
    assert result.comments[0].author == "Reader"
    assert result.author.avatar is not None
    assert result.comments[0].avatar is not None
    assert result.comments[1].avatar is None
    assert {
        call.args[0]
        for call in downloader.download.call_args_list
        if call.kwargs.get("default_suffix") == ".jpg"
    } >= {
        "https://cdn.ldstatic.com/user_avatar/linux.do/member/288/1_2.png",
        "https://cdn.ldstatic.com/user_avatar/linux.do/reader/288/2_2.png",
    }
    assert all(
        call.args[0] != "https://example.com/avatar/288.png"
        for call in downloader.download.call_args_list
    )
    http.get.assert_called_once()
    assert http.get.call_args.kwargs["headers"]["Cookie"] == "_t=test-session"
    assert http.get.call_args.kwargs["allow_redirects"] is False
    assert http.get.call_args.kwargs["impersonate"] == parser._impersonations()[0]
    assert all(
        "Cookie" not in call.kwargs.get("headers", {})
        for call in downloader.download.call_args_list
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "headers", "error"),
    [
        (401, {}, LoginRequiredError),
        (403, {"cf-mitigated": "challenge"}, VerificationRequiredError),
    ],
)
async def test_linuxdo_reports_access_requirements(
    make_parser, http, response, status, headers, error
):
    parser = make_parser(LinuxDoParser)
    parser.FINGERPRINT_RETRY_DELAY = 0
    replies = (
        [response(status=status, headers=headers)] * parser.MAX_FETCH_ATTEMPTS
        if headers.get("cf-mitigated") == "challenge"
        else [response(status=status, headers=headers)]
    )
    http.get.side_effect = replies

    with pytest.raises(error):
        await parser.parse(*parser.search_url(CASES["linuxdo"]["topic"].url))
    expected_calls = (
        parser.MAX_FETCH_ATTEMPTS if headers.get("cf-mitigated") == "challenge" else 1
    )
    assert http.get.call_count == expected_calls


@pytest.mark.asyncio
async def test_linuxdo_rotates_fingerprint_after_challenge(
    make_parser, http, response, body_response
):
    parser = make_parser(LinuxDoParser)
    parser.FINGERPRINT_RETRY_DELAY = 0
    url = CASES["linuxdo"]["topic"].url
    topic_id = int(url.rsplit("/", 1)[-1])
    payload = json.dumps(
        {
            "id": topic_id,
            "title": "Topic",
            "posts_count": 1,
            "post_stream": {"posts": [{"post_number": 1, "cooked": "<p>Body</p>"}]},
        }
    )
    http.get.side_effect = [
        response(status=403, headers={"cf-mitigated": "challenge"}),
        body_response(payload),
    ]

    result = await parser.parse(*parser.search_url(url))

    assert result.title == "Topic"
    assert [call.kwargs["impersonate"] for call in http.get.call_args_list] == list(
        parser._impersonations()[:2]
    )


@pytest.mark.asyncio
async def test_linuxdo_rotates_fingerprint_after_request_error(
    make_parser, http, body_response
):
    parser = make_parser(LinuxDoParser)
    parser.FINGERPRINT_RETRY_DELAY = 0
    url = CASES["linuxdo"]["topic"].url
    topic_id = int(url.rsplit("/", 1)[-1])
    payload = json.dumps(
        {
            "id": topic_id,
            "title": "Topic",
            "posts_count": 1,
            "post_stream": {"posts": [{"post_number": 1, "cooked": "<p>Body</p>"}]},
        }
    )
    http.get.side_effect = [RequestsError("boom"), body_response(payload)]

    result = await parser.parse(*parser.search_url(url))

    assert result.title == "Topic"
    assert http.get.call_count == 2


@pytest.mark.asyncio
async def test_linuxdo_maps_exhausted_request_errors_to_unavailable(make_parser, http):
    parser = make_parser(LinuxDoParser)
    parser.FINGERPRINT_RETRY_DELAY = 0
    http.get.side_effect = [RequestsError("boom")] * parser.MAX_FETCH_ATTEMPTS

    with pytest.raises(ContentUnavailableError, match="请求失败"):
        await parser.parse(*parser.search_url(CASES["linuxdo"]["topic"].url))
