"""Exercise Linux DO topic search."""

import json

import pytest
from curl_cffi.requests import BrowserType
from curl_cffi.requests.exceptions import ImpersonateError

from data.plugins.astrbot_plugin_parser.core.exception import (
    ContentUnavailableError,
    LoginRequiredError,
    ParseException,
    VerificationRequiredError,
)
from data.plugins.astrbot_plugin_parser.core.parsers import LinuxDoParser

pytestmark = pytest.mark.usefixtures("curl_http_bridge")


def _search_payload(prefix: int, size: int = 50) -> str:
    posts = [
        {
            "topic_id": prefix + index,
            "name": f"user{index}",
            "username": f"user{index}",
            "created_at": "2026-01-01T00:00:00Z",
            "blurb": f"Blurb {prefix + index}",
        }
        for index in range(size)
    ]
    topics = [
        {
            "id": prefix + index,
            "title": f"Topic {prefix + index}",
            "created_at": "2026-01-01T00:00:00Z",
            "posts_count": 1,
            "archetype": "regular",
            "visible": True,
        }
        for index in range(size)
    ]
    return json.dumps({"posts": posts, "topics": topics})


@pytest.mark.asyncio
async def test_linuxdo_search_normalizes_topics_and_deduplicates(
    make_parser, http, body_response, downloader
):
    parser = make_parser(
        LinuxDoParser,
        cookies=(
            "_t=test-session; _forum_session=forum-session; "
            "cf_clearance=cf-test; __cf_bm=bm-test"
        ),
    )
    http.get.side_effect = [
        body_response(
            json.dumps(
                {
                    "posts": [
                        {
                            "topic_id": 1001,
                            "name": "Alice",
                            "username": "alice",
                            "avatar_template": (
                                "/user_avatar/linux.do/alice/{size}/1_2.png"
                            ),
                            "created_at": "2026-01-01T00:00:00.500Z",
                            "blurb": " First  &amp; <tag>\n line ",
                            "post_number": 1,
                        },
                        {
                            "topic_id": 1002,
                            "name": "",
                            "username": "bob",
                            "avatar_template": (
                                "https://evil.example/avatar/{size}.png"
                            ),
                            "created_at": "not-a-date",
                            "blurb": "",
                        },
                        {
                            "topic_id": "1003",
                            "name": "Carol",
                            "username": "carol",
                            "created_at": "2026-01-03T00:00:00",
                            "blurb": "a" * 250,
                        },
                        {
                            "topic_id": 1001,
                            "name": "Duplicate",
                            "username": "duplicate",
                            "blurb": "duplicate",
                        },
                    ],
                    "topics": [
                        {
                            "id": 1001,
                            "title": " First & Topic ",
                            "fancy_title": "ignored",
                            "created_at": "2026-01-04T00:00:00Z",
                            "last_posted_at": "2026-01-02T00:00:00Z",
                            "posts_count": 5,
                        },
                        {
                            "id": 1002,
                            "title": "",
                            "fancy_title": "Fallback &amp; Title",
                            "created_at": "bad",
                            "posts_count": 1,
                        },
                        {
                            "id": 1003,
                            "title": "Long summary",
                            "created_at": "2026-01-01T00:00:00Z",
                        },
                    ],
                }
            )
        )
    ]

    results = await parser.search(" Linux DO ", count=10)

    assert len(results) == 3
    assert http.get.call_args.args[0] == (
        "https://linux.do/search.json?q=Linux+DO&page=1"
    )
    assert http.get.call_args.kwargs["headers"] == {
        "Accept": "application/json",
        "Cookie": "cf_clearance=cf-test; __cf_bm=bm-test",
    }
    assert http.get.call_args.kwargs["allow_redirects"] is False

    first, second, third = results
    assert first.platform.name == "linuxdo"
    assert first.platform.display_name == "LinuxDO"
    assert first.source_id == "1001"
    assert first.url == "https://linux.do/t/topic/1001"
    assert first.title == "First & Topic"
    assert first.summary == "First & <tag> line"
    assert first.author and first.author.name == "Alice"
    assert first.author.avatar is not None
    assert first.timestamp == 1767225600
    assert first.updated_at == 1767312000
    assert first.comment_count == 4
    assert first.contents is None
    assert first.cover is None
    keyword, searched = parser.search_url(first.url)
    assert keyword == "linux.do/t/"
    assert searched["id"] == "1001"

    assert second.source_id == "1002"
    assert second.title == "Fallback & Title"
    assert second.summary == ""
    assert second.author and second.author.name == "bob"
    assert second.author.avatar is None
    assert second.timestamp is None
    assert second.updated_at is None
    assert second.comment_count == 0

    assert third.source_id == "1003"
    assert third.title == "Long summary"
    assert third.summary == "a" * 200 + "…"
    assert third.author and third.author.name == "Carol"
    assert third.timestamp == 1767398400
    assert third.updated_at is None
    assert third.comment_count is None

    downloader.download.assert_called_once_with(
        "https://linux.do/user_avatar/linux.do/alice/288/1_2.png",
        default_suffix=".jpg",
        headers={"Referer": "https://linux.do/t/topic/1001"},
    )
    assert all(
        "Cookie" not in call.kwargs.get("headers", {})
        for call in downloader.download.call_args_list
    )


@pytest.mark.asyncio
async def test_linuxdo_search_maps_api_pages_and_limits_page_number(
    make_parser, http, body_response
):
    parser = make_parser(LinuxDoParser)
    http.get.side_effect = [
        body_response(_search_payload(1100)),
        body_response(_search_payload(1200)),
    ]

    page_two = await parser.search("python", page=2, count=20)
    page_three = await parser.search("python", page=3, count=20)

    assert [item.source_id for item in page_two] == [
        str(1100 + index) for index in range(50)
    ]
    assert [item.source_id for item in page_three] == [
        str(1200 + index) for index in range(50)
    ]
    assert http.get.call_args_list[0].args[0] == (
        "https://linux.do/search.json?q=python&page=2"
    )
    assert http.get.call_args_list[1].args[0] == (
        "https://linux.do/search.json?q=python&page=3"
    )

    calls_before_limit = http.get.call_count
    assert await parser.search("python", page=11, count=20) == []
    assert http.get.call_count == calls_before_limit


@pytest.mark.asyncio
async def test_linuxdo_search_handles_empty_results_and_invalid_arguments(
    make_parser, http, body_response
):
    parser = make_parser(LinuxDoParser)
    empty = json.dumps(
        {
            "posts": [],
            "users": [],
            "grouped_search_result": {"term": "none", "error": None},
        }
    )
    http.get.side_effect = [body_response(empty), body_response(empty)]

    assert await parser.search("none") == []
    http.get.assert_called_once()
    assert http.get.call_args.args[0] == "https://linux.do/search.json?q=none&page=1"
    assert http.get.call_args.kwargs["headers"] == {"Accept": "application/json"}
    assert http.get.call_args.kwargs["allow_redirects"] is False
    assert http.get.call_args.kwargs["impersonate"] == parser._impersonations()[0]

    http.get.reset_mock()
    http.get.side_effect = [body_response(empty)]
    assert await parser.search("python", page=0, count=5) == []
    assert http.get.call_args.args[0] == (
        "https://linux.do/search.json?q=python&page=1"
    )

    http.get.reset_mock()
    assert await parser.search("   ") == []
    assert await parser.search("python", count=0) == []
    http.get.assert_not_called()


@pytest.mark.asyncio
async def test_linuxdo_search_keeps_fixed_api_page_candidates(
    make_parser, http, body_response
):
    parser = make_parser(LinuxDoParser)
    http.get.side_effect = [body_response(_search_payload(3000))]

    results = await parser.search("python", count=2)

    assert [item.source_id for item in results] == [
        str(3000 + index) for index in range(50)
    ]
    assert http.get.call_args.args[0] == (
        "https://linux.do/search.json?q=python&page=1"
    )


@pytest.mark.asyncio
async def test_linuxdo_search_excludes_private_and_invisible_topics(
    make_parser, http, body_response
):
    parser = make_parser(
        LinuxDoParser,
        cookies=(
            "_t=test-session; _forum_session=forum-session; "
            "cf_clearance=cf-test; cf_chl_2=challenge-token"
        ),
    )
    payload = json.dumps(
        {
            "posts": [
                {"topic_id": 2101, "username": "private-message"},
                {"topic_id": 2102, "username": "invisible"},
                {"topic_id": 2103, "username": "public"},
            ],
            "topics": [
                {
                    "id": 2101,
                    "title": "Private message topic",
                    "archetype": "private_message",
                    "visible": True,
                },
                {
                    "id": 2102,
                    "title": "Invisible topic",
                    "archetype": "regular",
                    "visible": False,
                },
                {
                    "id": 2103,
                    "title": "Public topic",
                    "archetype": "regular",
                    "visible": True,
                },
            ],
        }
    )
    http.get.side_effect = [body_response(payload)]

    results = await parser.search("secret")

    assert http.get.call_args.kwargs["headers"] == {
        "Accept": "application/json",
        "Cookie": "cf_clearance=cf-test; cf_chl_2=challenge-token",
    }
    assert [item.source_id for item in results] == ["2103"]


@pytest.mark.asyncio
async def test_linuxdo_requests_forward_configured_user_agent(
    make_parser, http, body_response
):
    user_agent = "Mozilla/5.0 LinuxDOBrowser/1.0"
    parser = make_parser(
        LinuxDoParser,
        cookies="cf_clearance=cf-test; _t=account-session",
        user_agent=user_agent,
    )
    http.get.side_effect = [
        body_response(json.dumps({"posts": [], "topics": []})),
        body_response(
            json.dumps(
                {
                    "id": 3435414,
                    "title": "Topic",
                    "posts_count": 1,
                    "post_stream": {
                        "posts": [
                            {
                                "post_number": 1,
                                "cooked": "<p>Body</p>",
                            }
                        ]
                    },
                }
            )
        ),
    ]

    assert await parser.search("python") == []
    assert http.get.call_args.kwargs["headers"] == {
        "Accept": "application/json",
        "User-Agent": user_agent,
        "Cookie": "cf_clearance=cf-test",
    }

    await parser.parse(*parser.search_url("https://linux.do/t/topic/3435414"))
    assert http.get.call_args.kwargs["headers"] == {
        "Accept": "application/json",
        "User-Agent": user_agent,
        "Cookie": "cf_clearance=cf-test; _t=account-session",
    }


@pytest.mark.asyncio
async def test_linuxdo_search_skips_invalid_rows_and_duplicates(
    make_parser, http, body_response
):
    parser = make_parser(LinuxDoParser)
    payload = json.dumps(
        {
            "posts": [
                {"topic_id": 0, "name": "invalid"},
                {"topic_id": "abc", "name": "invalid"},
                {"topic_id": 2001, "name": "Valid"},
                {"topic_id": 2002, "name": "No title"},
                {"topic_id": 1999, "name": "No topic"},
                {"topic_id": 2001, "name": "Duplicate"},
            ],
            "topics": [
                {"id": 2001, "title": "Valid topic"},
                {"id": 2002, "title": "   "},
                {"id": 2002, "title": "Fancy", "fancy_title": "   "},
            ],
        }
    )
    http.get.side_effect = [body_response(payload)]

    results = await parser.search("python", count=100)

    assert [item.source_id for item in results] == ["2001"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "headers", "error", "match"),
    [
        (401, {}, LoginRequiredError, "Cookie"),
        (
            302,
            {"Location": "https://linux.do/login?return_path=%2Fsearch"},
            LoginRequiredError,
            "Cookie",
        ),
        (
            403,
            {"cf-mitigated": "challenge"},
            VerificationRequiredError,
            "网页验证",
        ),
        (403, {}, ContentUnavailableError, "不可用"),
        (404, {}, ContentUnavailableError, "不存在"),
        (410, {}, ContentUnavailableError, "不存在"),
        (429, {}, ContentUnavailableError, "频繁"),
        (503, {}, ContentUnavailableError, "HTTP 503"),
    ],
)
async def test_linuxdo_search_reports_request_errors(
    make_parser, http, response, status, headers, error, match
):
    parser = make_parser(LinuxDoParser)
    parser.FINGERPRINT_RETRY_DELAY = 0
    if headers.get("cf-mitigated") == "challenge":
        replies = [
            response(status=status, headers=headers)
        ] * (parser.MAX_FETCH_ATTEMPTS * 2)
    else:
        replies = [response(status=status, headers=headers)]
    http.get.side_effect = replies

    with pytest.raises(error, match=match):
        await parser.search("python")
    expected_calls = (
        parser.MAX_FETCH_ATTEMPTS * 2
        if headers.get("cf-mitigated") == "challenge"
        else 1
    )
    assert http.get.call_count == expected_calls


@pytest.mark.asyncio
async def test_linuxdo_search_rotates_fingerprint_after_challenge(
    make_parser, http, response, body_response
):
    parser = make_parser(LinuxDoParser)
    parser.FINGERPRINT_RETRY_DELAY = 0
    http.get.side_effect = [
        response(status=403, headers={"cf-mitigated": "challenge"}),
        body_response(json.dumps({"posts": [], "topics": []})),
    ]

    assert await parser.search("python") == []
    assert [call.kwargs["impersonate"] for call in http.get.call_args_list] == list(
        parser._impersonations()[:2]
    )


@pytest.mark.asyncio
async def test_linuxdo_search_falls_back_to_query_endpoint_on_persistent_challenge(
    make_parser, http, response, body_response
):
    parser = make_parser(LinuxDoParser)
    parser.FINGERPRINT_RETRY_DELAY = 0
    http.get.side_effect = [
        *[response(status=403, headers={"cf-mitigated": "challenge"})]
        * parser.MAX_FETCH_ATTEMPTS,
        body_response(
            json.dumps(
                {
                    "posts": [{"topic_id": 3435414, "username": "006lp"}],
                    "topics": [{"id": 3435414, "title": "Fallback topic"}],
                }
            )
        ),
    ]

    results = await parser.search("python")

    assert [item.source_id for item in results] == ["3435414"]
    assert http.get.call_args_list[-1].args[0] == (
        "https://linux.do/search/query.json?term=python"
    )
    assert len(http.get.call_args_list) == parser.MAX_FETCH_ATTEMPTS + 1


@pytest.mark.asyncio
async def test_linuxdo_search_stops_later_pages_after_query_fallback(
    make_parser, http, response, body_response
):
    parser = make_parser(LinuxDoParser)
    parser.FINGERPRINT_RETRY_DELAY = 0
    http.get.side_effect = [
        *[response(status=403, headers={"cf-mitigated": "challenge"})]
        * parser.MAX_FETCH_ATTEMPTS,
        body_response(
            json.dumps(
                {
                    "posts": [{"topic_id": 3435414, "username": "006lp"}],
                    "topics": [{"id": 3435414, "title": "Fallback topic"}],
                }
            )
        ),
    ]

    results = await parser.search("python")
    calls_after_first_page = len(http.get.call_args_list)
    second_page = await parser.search("python", page=2)

    assert [item.source_id for item in results] == ["3435414"]
    assert second_page == []
    assert len(http.get.call_args_list) == calls_after_first_page


def test_linuxdo_impersonations_filter_unsupported_browsers(make_parser):
    parser = make_parser(LinuxDoParser)
    parser.FINGERPRINTS = ("not-a-real-browser", *parser.FINGERPRINTS)
    supported = {
        item.value for item in BrowserType if isinstance(item.value, str)
    }

    candidates = parser._impersonations()

    assert candidates
    assert "not-a-real-browser" not in candidates
    assert set(candidates) <= supported


@pytest.mark.asyncio
async def test_linuxdo_search_retries_next_fingerprint_after_impersonate_error(
    make_parser, http, body_response
):
    parser = make_parser(LinuxDoParser)
    parser.FINGERPRINT_RETRY_DELAY = 0
    http.get.side_effect = [
        ImpersonateError("unsupported"),
        body_response(json.dumps({"posts": [], "topics": []})),
    ]

    assert await parser.search("python") == []
    assert [call.kwargs["impersonate"] for call in http.get.call_args_list] == list(
        parser._impersonations()[:2]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [
        "not-json",
        "{",
        "[]",
        "null",
        json.dumps({"topics": []}),
        json.dumps({"posts": {}}),
        json.dumps({"posts": [{"topic_id": 1}], "topics": "bad"}),
    ],
)
async def test_linuxdo_search_rejects_invalid_payloads(
    make_parser, http, body_response, payload
):
    parser = make_parser(LinuxDoParser)
    http.get.side_effect = [body_response(payload)]

    with pytest.raises(ParseException, match="无效"):
        await parser.search("python")
