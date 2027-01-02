"""Exercise Coolapk keyword search without contacting the live API."""

import base64
import threading
from unittest.mock import AsyncMock, Mock

import pytest
from aiohttp import ClientError
from data.plugins.astrbot_plugin_parser.core.exception import (
    ContentUnavailableError,
    ParseException,
)
from data.plugins.astrbot_plugin_parser.core.models import MediaSource
from data.plugins.astrbot_plugin_parser.core.parsers import CoolapkParser
from data.plugins.astrbot_plugin_parser.core.parsers import coolapk as coolapk_module


def _row(post_id="75915649", **overrides):
    row = {
        "id": post_id,
        "uid": "41282385",
        "username": "夔溟",
        "userAvatar": "http://avatar.coolapk.com/u/avatar.jpg",
        "title": "夔溟的动态",
        "message_title": "",
        "message": "<p>正文第一行</p><p>第二行 查看更多</p>",
        "dateline": "1798855507",
        "replynum": "7",
        "likenum": "1",
        "forwardnum": "0",
        "message_cover": "",
        "pic": "http://image.coolapk.com/feed/cover.jpg",
        "picArr": ["http://image.coolapk.com/feed/pic0.jpg"],
        "entityType": "feed",
        "feedType": "feed",
    }
    row.update(overrides)
    return row


@pytest.fixture
def token_maker(monkeypatch):
    maker = Mock(return_value="v3testtoken")
    monkeypatch.setattr(coolapk_module, "_make_token", maker)
    return maker


@pytest.fixture
def fixed_token(token_maker):
    return "v3testtoken"


def test_coolapk_device_id_is_persisted_per_install(tmp_path):
    first_dir = tmp_path / "first-install"
    second_dir = tmp_path / "second-install"
    first = coolapk_module._load_device_id(first_dir)
    assert first == coolapk_module._load_device_id(first_dir)
    second = coolapk_module._load_device_id(second_dir)
    assert first != second
    assert len(first) == len(second) == 138
    assert "=" not in first and "=" not in second
    for data_dir, expected in ((first_dir, first), (second_dir, second)):
        assert (data_dir / coolapk_module._DEVICE_FILE).read_text(
            encoding="ascii"
        ) == expected


@pytest.fixture
def media(downloader, tmp_path):
    downloader.download.side_effect = lambda url, **_: MediaSource(
        url=url, path=tmp_path / "media.jpg"
    )
    return downloader


@pytest.mark.asyncio
async def test_coolapk_search_maps_request_and_candidate(
    make_parser, http, response, media, fixed_token, token_maker
):
    parser = make_parser(CoolapkParser)
    http.get.side_effect = [response({"data": [_row()]})]

    results = await parser.search("原神", page=1, count=10)

    assert len(results) == 1
    post = results[0]
    assert post.platform is parser.platform
    assert post.source_id == "75915649"
    assert post.url == "https://www.coolapk.com/feed/75915649"
    assert post.title == "正文第一行"
    assert post.summary == "正文第一行 第二行"
    assert post.contents is None
    assert post.timestamp == 1798855507
    assert (post.comment_count, post.like_count, post.share_count) == (7, 1, 0)
    assert post.author is not None
    assert post.author.name == "夔溟"
    assert post.author.source_id == "41282385"
    assert post.author.avatar is not None
    assert post.author.avatar.url == "https://avatar.coolapk.com/u/avatar.jpg"
    assert post.cover is not None
    assert post.cover.source.url == "https://image.coolapk.com/feed/cover.jpg"
    assert parser.search_url(post.url)[0] == "coolapk.com/feed/"

    call = http.get.call_args
    assert call.args[0] == "https://api.coolapk.com/v6/search"
    assert call.kwargs["params"] == {
        "type": "feed",
        "feedType": "all",
        "sort": "default",
        "searchValue": "原神",
        "page": 1,
        "showAnonymous": -1,
    }
    assert call.kwargs["allow_redirects"] is False
    headers = call.kwargs["headers"]
    assert headers["X-App-Token"] == fixed_token
    assert headers["X-App-Device"] == parser._device_id
    token_maker.assert_called_once_with(parser._device_id)
    assert headers["X-App-Id"] == "com.coolapk.market"
    assert headers["X-App-Version"] == "16.7.5"
    assert headers["X-App-Code"] == "2612081"
    assert headers["X-App-Supported"] == "2612081"
    assert headers["User-Agent"].endswith("+CoolMarket/16.7.5-2612081-universal")
    assert "Cookie" not in headers


@pytest.mark.asyncio
async def test_coolapk_search_keeps_full_fixed_page(
    make_parser, http, response, media, fixed_token
):
    parser = make_parser(CoolapkParser)
    http.get.side_effect = [response({"data": [_row(str(i)) for i in range(1, 21)]})]

    results = await parser.search("原神", page=2, count=1)

    assert [post.source_id for post in results] == [str(i) for i in range(1, 21)]
    assert http.get.call_args.kwargs["params"]["page"] == 2


@pytest.mark.asyncio
async def test_coolapk_search_normalizes_fallbacks_and_skips_invalid_rows(
    make_parser, http, response, media, fixed_token
):
    parser = make_parser(CoolapkParser)
    rows = [
        _row(
            "75915649",
            message_title="文章标题",
            message="<p>摘要内容</p>",
            message_cover="https://example.org/foreign.jpg",
            pic="",
            picArr=["http://image.coolapk.com/feed/fallback.jpg"],
        ),
        "not a row",
        _row("75915649"),
        _row("bad-id"),
        _row("0"),
        _row("75915650", entityType="article"),
        _row(
            "75915651",
            username="",
            title="",
            message="",
            message_title="",
            message_cover="",
            pic="",
            picArr=[],
            userAvatar="https://example.org/avatar.jpg",
        ),
        _row("75915652", message="<p>只有一行</p>"),
        _row("75915653", message="<p>" + ("长" * 260) + "</p>"),
    ]
    http.get.side_effect = [response({"data": rows})]

    results = await parser.search("原神")

    assert [post.source_id for post in results] == [
        "75915649",
        "75915651",
        "75915652",
        "75915653",
    ]
    first, fallback, single_line, long_text = results
    assert first.title == "文章标题"
    assert first.summary == "摘要内容"
    assert first.cover is not None
    assert first.cover.source.url == "https://image.coolapk.com/feed/fallback.jpg"
    assert fallback.title == "酷安动态 75915651"
    assert fallback.author is None
    assert fallback.cover is None
    assert single_line.title == "只有一行"
    assert single_line.summary == ""
    assert long_text.summary.endswith("…")
    assert len(long_text.summary) == 201
    assert "https://example.org/foreign.jpg" not in [
        call.args[0] for call in media.download.call_args_list
    ]


@pytest.mark.asyncio
async def test_coolapk_search_returns_empty_without_a_request(
    make_parser, http, fixed_token, token_maker
):
    parser = make_parser(CoolapkParser)

    assert await parser.search("   ") == []
    assert await parser.search("原神", count=0) == []
    http.get.assert_not_called()
    token_maker.assert_not_called()


@pytest.mark.asyncio
async def test_coolapk_search_generates_token_off_event_loop(
    make_parser, http, response, media, monkeypatch
):
    parser = make_parser(CoolapkParser)
    loop_thread = threading.get_ident()
    token_threads = []

    def fake_token(device_id):
        token_threads.append(threading.get_ident())
        return "v3testtoken"

    monkeypatch.setattr(coolapk_module, "_make_token", fake_token)
    http.get.side_effect = [response({"data": []})]

    assert await parser.search("原神") == []
    assert token_threads and token_threads[0] != loop_thread


@pytest.mark.asyncio
async def test_coolapk_search_returns_empty_for_empty_data(
    make_parser, http, response, fixed_token
):
    parser = make_parser(CoolapkParser)
    http.get.side_effect = [response({"data": []})]

    assert await parser.search("原神", page=0) == []
    assert http.get.call_args.kwargs["params"]["page"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "message"),
    [
        (403, "HTTP 403"),
        (429, "频繁"),
        (567, "风控"),
        (500, "HTTP 500"),
    ],
)
async def test_coolapk_search_maps_http_errors(
    make_parser, http, response, fixed_token, status, message
):
    parser = make_parser(CoolapkParser)
    http.get.side_effect = [response(status=status)]

    with pytest.raises(ContentUnavailableError, match=message):
        await parser.search("原神")


@pytest.mark.asyncio
async def test_coolapk_search_maps_invalid_json_and_structure(
    make_parser, http, response, fixed_token
):
    parser = make_parser(CoolapkParser)
    broken = response()
    broken.read = AsyncMock(return_value=b"{broken")
    http.get.side_effect = [broken]
    with pytest.raises(ParseException, match="无效数据"):
        await parser.search("原神")

    http.get.side_effect = [response([1])]
    with pytest.raises(ParseException, match="无效数据"):
        await parser.search("原神")

    http.get.side_effect = [response({"data": {}})]
    with pytest.raises(ParseException, match="无效数据"):
        await parser.search("原神")


@pytest.mark.asyncio
async def test_coolapk_search_maps_network_and_token_errors(
    make_parser, http, monkeypatch
):
    parser = make_parser(CoolapkParser)
    http.get.side_effect = ClientError("network down")

    def fail_token(device_id):
        raise ValueError("no token")

    monkeypatch.setattr(coolapk_module, "_make_token", fail_token)
    with pytest.raises(ContentUnavailableError, match="暂不可用"):
        await parser.search("原神")
    http.get.assert_not_called()

    monkeypatch.setattr(coolapk_module, "_make_token", lambda device_id: "v3testtoken")
    with pytest.raises(ContentUnavailableError, match="暂不可用"):
        await parser.search("原神")


def test_coolapk_token_format_retry_and_exhaustion(monkeypatch):
    device_id = "test-device"
    token = coolapk_module._make_token(device_id, timestamp=1798855507)
    assert token.startswith("v3")
    assert len(token) == 82 and "=" not in token
    decoded = base64.b64decode(token[2:] + "=" * (-len(token[2:]) % 4))
    assert decoded.startswith(b"$2y$10$")

    calls = []

    def flaky_hashpw(password, setting):
        calls.append(setting)
        if len(calls) == 1:
            raise ValueError("Invalid salt")
        return b"$2b$10$" + b"a" * 53

    monkeypatch.setattr(coolapk_module.bcrypt, "hashpw", flaky_hashpw)
    token = coolapk_module._make_token(device_id, timestamp=1798855507)
    assert len(calls) == 2
    assert base64.b64decode(token[2:] + "=" * (-len(token[2:]) % 4)).startswith(
        b"$2y$10$"
    )

    def always_invalid(password, setting):
        calls.append(setting)
        raise ValueError("Invalid salt")

    calls.clear()
    monkeypatch.setattr(coolapk_module.bcrypt, "hashpw", always_invalid)
    with pytest.raises(ValueError, match="token generation failed"):
        coolapk_module._make_token(device_id, timestamp=1798855507)
    assert len(calls) == 30
