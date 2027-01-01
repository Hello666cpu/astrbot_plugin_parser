"""Exercise CNB public search."""

import json

import pytest

from data.plugins.astrbot_plugin_parser.core.exception import (
    ContentUnavailableError,
    ParseException,
)
from data.plugins.astrbot_plugin_parser.core.parsers import CNBParser

SEARCH_URL = "https://cnb.cool/search"


def _repo_row(**overrides):
    row = {
        "path": "bugcool/TLOC26/Rustlings",
        "description": "导学阶段 <em>Rust</em> &amp; 实验仓库",
        "visibility_level": "Public",
        "language": {"language": "Rust", "color": "#dea584"},
        "fork_count": 3,
        "star_count": 2,
        "topics": None,
        "flags": "Unknown",
    }
    row.update(overrides)
    return row


def _issue_row(**overrides):
    row = {
        "number": 42,
        "repo_slug": "team/repo",
        "title": "修复 <em>搜索</em> &amp; 过滤",
        "state": 1,
        "author": {"nickname": "Alice", "username": "alice"},
        "comment_counts": 3,
        "created_time": "2026-01-01T08:00:00Z",
        "updated_time": "2026-01-01T09:00:00Z",
        "highlight": {"body": ["找出 <em>BUG</em> &amp; 边界问题"]},
        "repo_visibility_level": "Public",
    }
    row.update(overrides)
    return row


def _pull_row(**overrides):
    row = {
        "number": "86",
        "repo_slug": "v5.0/npc",
        "title": "Fix <em>search</em>",
        "state": 2,
        "is_merged": True,
        "author": {"nickname": "Bob", "username": "bob"},
        "comment_counts": 2,
        "created_time": "2026-01-02T08:00:00Z",
        "updated_time": "2026-01-02T09:00:00Z",
        "highlight": {"body": ["PR <em>body</em>"]},
        "repo_visibility_level": "Public",
    }
    row.update(overrides)
    return row


@pytest.mark.asyncio
async def test_cnb_search_maps_public_results_and_omits_cookies(
    make_parser, http, body_response, downloader
):
    parser = make_parser(CNBParser, cookies="cnb_session=session-secret")
    http.get.side_effect = [
        body_response(json.dumps({"results": [_repo_row()]})),
        body_response(json.dumps({"results": [_issue_row()]})),
        body_response(json.dumps({"results": [_pull_row()]})),
    ]

    assert parser.supports_search
    posts = await parser.search("  query & bug ", page=2, count=5)

    assert [post.url for post in posts] == [
        "https://cnb.cool/bugcool/TLOC26/Rustlings",
        "https://cnb.cool/team/repo/-/issues/42",
        "https://cnb.cool/v5.0/npc/-/pulls/86",
    ]
    repo, issue, pull = posts
    assert repo.platform.name == "cnb"
    assert repo.source_id == "bugcool/TLOC26/Rustlings"
    assert repo.title == "bugcool/TLOC26/Rustlings"
    assert repo.summary == "导学阶段 Rust & 实验仓库"
    assert repo.author is not None
    assert repo.author.name == "bugcool"
    assert repo.author.source_id == "bugcool"
    assert repo.author.profile_url == "https://cnb.cool/bugcool"
    assert repo.author.avatar is None
    assert repo.favorite_count == 2
    assert repo.contents is None
    assert repo.repo_visibility == "public"
    assert repo.is_private is False
    assert issue.source_id == "team/repo#issue:42"
    assert issue.title == "修复 搜索 & 过滤"
    assert issue.summary == "找出 BUG & 边界问题"
    assert issue.author is not None
    assert issue.author.name == "Alice"
    assert issue.author.source_id == "alice"
    assert issue.author.profile_url == "https://cnb.cool/alice"
    assert issue.author.avatar is not None
    assert issue.timestamp == 1767254400
    assert issue.updated_at == 1767258000
    assert issue.comment_count == 3
    assert issue.contents is None
    assert issue.repo_visibility == "public"
    assert issue.is_private is False
    assert pull.source_id == "v5.0/npc#pull:86"
    assert pull.title == "Fix search"
    assert pull.summary == "PR body"
    assert pull.comment_count == 2
    assert pull.repo_visibility == "public"

    assert [call.args[0] for call in http.get.call_args_list] == [
        SEARCH_URL,
        SEARCH_URL,
        SEARCH_URL,
    ]
    expected_params = {
        "key": "query & bug",
        "page": 2,
        "page_size": 2,
        "order_by": "",
        "scope": "public",
        "desc": "true",
    }
    for call, type_value in zip(
        http.get.call_args_list,
        ("repo", "issue", "pull_request"),
        strict=True,
    ):
        assert call.kwargs["params"] == {**expected_params, "type": type_value}
        assert call.kwargs["headers"]["Accept"] == "application/json"
        assert "Cookie" not in call.kwargs["headers"]
        assert call.kwargs["allow_redirects"] is False
    assert downloader.download.call_count >= 2


@pytest.mark.asyncio
async def test_cnb_search_filters_non_public_and_malformed_rows(
    make_parser, http, body_response
):
    parser = make_parser(CNBParser)
    duplicate = _issue_row()
    http.get.side_effect = [
        body_response(
            json.dumps(
                {
                    "results": [
                        _repo_row(visibility_level="Private"),
                        _repo_row(visibility_level="Secret"),
                        _repo_row(visibility_level=None),
                        _repo_row(path="../etc"),
                        _repo_row(path="single-segment"),
                        "not a row",
                        _repo_row(),
                        _repo_row(),
                    ]
                }
            )
        ),
        body_response(
            json.dumps(
                {
                    "results": [
                        _issue_row(repo_visibility_level="Private"),
                        _issue_row(repo_visibility_level="Secret"),
                        _issue_row(repo_visibility_level=None),
                        _issue_row(number=0),
                        _issue_row(number=True),
                        _issue_row(repo_slug="../etc"),
                        _issue_row(title="  "),
                        "not a row",
                        _issue_row(),
                        duplicate,
                    ]
                }
            )
        ),
        body_response(json.dumps({"results": None})),
    ]

    posts = await parser.search("query", page=0, count=10)

    assert [post.source_id for post in posts] == [
        "bugcool/TLOC26/Rustlings",
        "team/repo#issue:42",
    ]
    assert posts[0].is_private is False
    assert posts[0].repo_visibility == "public"
    assert posts[1].is_private is False
    assert posts[1].repo_visibility == "public"
    for call in http.get.call_args_list:
        assert call.kwargs["params"]["page"] == 1
        assert call.kwargs["params"]["page_size"] == 4


@pytest.mark.asyncio
async def test_cnb_search_returns_remaining_types_when_one_fails(
    make_parser, http, body_response, response
):
    parser = make_parser(CNBParser)
    http.get.side_effect = [
        response(status=500),
        body_response(json.dumps({"results": [_issue_row()]})),
        body_response(json.dumps({"results": [_pull_row()]})),
    ]

    posts = await parser.search("query")

    assert [post.source_id for post in posts] == [
        "team/repo#issue:42",
        "v5.0/npc#pull:86",
    ]


@pytest.mark.asyncio
async def test_cnb_search_raises_first_error_when_all_types_fail(
    make_parser, http, response
):
    parser = make_parser(CNBParser)
    http.get.side_effect = [
        response(status=500),
        response(status=403),
        response(status=403),
    ]

    with pytest.raises(ParseException, match="CNB 搜索 请求失败（HTTP 500）"):
        await parser.search("query")


@pytest.mark.asyncio
async def test_cnb_search_rejects_invalid_payloads(make_parser, http, body_response):
    parser = make_parser(CNBParser)
    http.get.side_effect = [
        body_response("not-json"),
        body_response(json.dumps({"results": "invalid"})),
        body_response(json.dumps({})),
    ]

    with pytest.raises(ParseException, match="CNB 搜索返回了无效结果"):
        await parser.search("query")

    http.get.side_effect = [
        body_response(json.dumps({})),
        body_response(json.dumps({})),
        body_response(json.dumps({})),
    ]
    with pytest.raises(ParseException, match="CNB 搜索返回了无效结果"):
        await parser.search("query")


@pytest.mark.asyncio
async def test_cnb_search_skips_empty_input_and_caps_page_size(
    make_parser, http, body_response
):
    parser = make_parser(CNBParser)
    assert await parser.search("   ") == []
    assert await parser.search("query", count=0) == []
    http.get.side_effect = [
        body_response(json.dumps({"results": []})),
        body_response(json.dumps({"results": []})),
        body_response(json.dumps({"results": []})),
    ]

    assert await parser.search("query", page=1, count=200) == []
    assert [
        call.kwargs["params"]["page_size"] for call in http.get.call_args_list
    ] == [50, 50, 50]


@pytest.mark.asyncio
async def test_cnb_search_turns_403_into_content_unavailable(
    make_parser, http, response
):
    parser = make_parser(CNBParser)
    http.get.side_effect = [
        response(status=403),
        response(status=403),
        response(status=403),
    ]

    with pytest.raises(ContentUnavailableError, match="CNB 搜索 不存在或无法公开访问"):
        await parser.search("query")
