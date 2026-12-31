"""Exercise CSDN WeChat and App QR login."""

import base64
import json
from io import BytesIO

import httpx
import pytest
from PIL import Image

from data.plugins.astrbot_plugin_parser.core.login.base import (
    LoginPollState,
    PlatformLoginError,
    PlatformUser,
    PlatformVerificationRequired,
)
from data.plugins.astrbot_plugin_parser.core.login.qr import QRLogin
from data.plugins.astrbot_plugin_parser.core.parsers.csdn import CSDNParser
from data.plugins.astrbot_plugin_parser.core.parsers.csdn.login import (
    CSDNCredentialsRejected,
    CSDNLogin,
    CSDNLoginProvider,
)

PNG_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk"
    "+A8AAQUBAScY42YAAAAASUVORK5CYII="
)
SCENE_ID = "plwxapplates0000000363555563"
APP_TOKEN = "app-token_1"
APP_QR_URL = f"https://passport.csdn.net/v1/api/app/scan/login/{APP_TOKEN}"


def _decode_qr_png(image_bytes: bytes) -> str:
    """Decode the clean version 4-M QR image rendered by the login helper."""

    with Image.open(BytesIO(image_bytes), formats=("PNG",)) as image:
        gray = image.convert("L")
        dark = gray.point(lambda value: 255 if value < 128 else 0)
        bounds = dark.getbbox()
        assert bounds is not None
        left, top, right, bottom = bounds
        assert right - left == bottom - top
        run = 0
        x = left
        while x < gray.width and gray.getpixel((x, top + 2)) < 128:
            run += 1
            x += 1
        box_size = run // 7
        assert box_size > 0
        modules = round((right - left) / box_size)
        assert modules == 33
        matrix = [
            [
                1
                if gray.getpixel(
                    (
                        left + col * box_size + box_size // 2,
                        top + row * box_size + box_size // 2,
                    )
                )
                < 128
                else 0
                for col in range(modules)
            ]
            for row in range(modules)
        ]

    def is_function(row: int, col: int) -> bool:
        if row < 9 and col < 9:
            return True
        if row < 9 and col >= modules - 8:
            return True
        if row >= modules - 8 and col < 9:
            return True
        if row == 6 or col == 6:
            return True
        return 24 <= row <= 28 and 24 <= col <= 28

    def masked(mask: int, row: int, col: int) -> bool:
        return (
            (row + col) % 2 == 0,
            row % 2 == 0,
            col % 3 == 0,
            (row + col) % 3 == 0,
            (row // 2 + col // 3) % 2 == 0,
            (row * col) % 2 + (row * col) % 3 == 0,
            ((row * col) % 2 + (row * col) % 3) % 2 == 0,
            ((row + col) % 2 + (row * col) % 3) % 2 == 0,
        )[mask]

    for mask in range(8):
        bits: list[int] = []
        col = modules - 1
        upward = True
        while col > 0:
            if col == 6:
                col -= 1
            rows = (
                range(modules - 1, -1, -1)
                if upward
                else range(modules)
            )
            for row in rows:
                for current_col in (col, col - 1):
                    if not is_function(row, current_col):
                        bit = matrix[row][current_col]
                        if masked(mask, row, current_col):
                            bit ^= 1
                        bits.append(bit)
            upward = not upward
            col -= 2
        codewords = [
            int("".join(str(bit) for bit in bits[index:index + 8]), 2)
            for index in range(0, len(bits) - 7, 8)
        ]
        data_codewords = codewords[:64]
        stream = bytes(data_codewords[0::2] + data_codewords[1::2])
        bitstream = "".join(f"{value:08b}" for value in stream)
        if int(bitstream[:4], 2) != 4:
            continue
        length = int(bitstream[4:12], 2)
        if not 0 < length <= len(stream) - 1:
            continue
        end = 12 + length * 8
        if bitstream[end:end + 4] != "0000":
            continue
        padding = bytes(
            int(bitstream[index:index + 8], 2)
            for index in range(end + 4, len(bitstream), 8)
        )
        if any(
            value != (0xEC if index % 2 == 0 else 0x11)
            for index, value in enumerate(padding)
        ):
            continue
        return bytes(
            int(bitstream[index:index + 8], 2)
            for index in range(12, end, 8)
        ).decode("utf-8")
    raise AssertionError("Could not decode QR payload")


def _json_response(request: httpx.Request, payload: dict, **kwargs) -> httpx.Response:
    return httpx.Response(200, request=request, json=payload, **kwargs)


def _csrf_headers(request: httpx.Request) -> None:
    assert request.method == "POST"
    assert request.headers["X-Requested-With"] == "XMLHttpRequest"
    assert request.headers["Referer"] == "https://passport.csdn.net/login"


def _wechat_challenge_response(request: httpx.Request) -> httpx.Response:
    _csrf_headers(request)
    assert request.content == b""
    return _json_response(
        request,
        {
            "status": True,
            "message": "success",
            "code": "0",
            "data": {
                "qrCodeUrl": "data:image/png;base64,"
                + base64.b64encode(PNG_BYTES).decode(),
                "isPrompt": False,
                "sceneId": SCENE_ID,
            },
        },
    )


def _app_challenge_response(request: httpx.Request) -> httpx.Response:
    _csrf_headers(request)
    assert request.content == b""
    return _json_response(
        request,
        {
            "code": "0",
            "data": {
                "code": 0,
                "url": f"https://passport.csdn.net/v1/api/app/scan/login/{APP_TOKEN}",
                "token": APP_TOKEN,
            },
            "message": "success",
            "status": True,
        },
    )


@pytest.mark.asyncio
async def test_parser_exposes_qr_login(make_parser):
    parser = make_parser(CSDNParser)
    assert parser.login_flow.__func__ is QRLogin.run
    assert parser.check_login.__func__ is CSDNLogin.check


@pytest.mark.asyncio
async def test_csdn_wechat_login_creates_challenge(make_parser_config):
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_wechat_challenge_response)
    ) as client:
        provider = CSDNLoginProvider(make_parser_config("csdn"), client=client)
        challenge = await provider.create_qr_challenge()

    assert challenge.session_key == f"wechat:{SCENE_ID}"
    assert challenge.image_bytes == PNG_BYTES
    assert challenge.expires_in_seconds == 300


@pytest.mark.asyncio
async def test_csdn_wechat_login_polls_scan_confirm_and_saves_cookies(
    make_parser_config,
):
    stage = {"check": 0, "login": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/register/pc/wxapplets/createQrCode":
            return _wechat_challenge_response(request)
        if request.url.path == "/v1/register/pc/wxapplets/checkScan":
            _csrf_headers(request)
            assert json.loads(request.content) == {"sceneId": SCENE_ID}
            assert request.headers["Content-Type"].startswith("application/json")
            stage["check"] += 1
            if stage["check"] == 1:
                return _json_response(
                    request,
                    {
                        "status": False,
                        "message": "用户未扫码",
                        "code": "1070",
                        "data": None,
                    },
                )
            return _json_response(
                request, {"status": True, "message": "success", "code": "0"}
            )
        if request.url.path == "/v1/register/pc/wxapplets/doLogin":
            _csrf_headers(request)
            assert json.loads(request.content) == {"sceneId": SCENE_ID}
            stage["login"] += 1
            if stage["login"] == 1:
                return _json_response(
                    request,
                    {
                        "status": False,
                        "message": "用户已扫码，请在手机上确认",
                        "code": "1070",
                    },
                )
            return _json_response(
                request,
                {
                    "status": True,
                    "message": "success",
                    "code": "0",
                    "data": {"redirectUrl": "https://www.csdn.net/"},
                },
                headers=[
                    (
                        "Set-Cookie",
                        "UserToken=token-secret; Domain=.csdn.net; Path=/; HttpOnly",
                    ),
                    ("Set-Cookie", "UserNick=Ada; Domain=.csdn.net; Path=/"),
                    (
                        "Set-Cookie",
                        "UserInfo=profile-secret; Domain=passport.csdn.net; Path=/",
                    ),
                    ("Set-Cookie", "foreign=skip; Domain=example.com; Path=/"),
                ],
            )
        raise AssertionError(f"unexpected request: {request.method} {request.url}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = CSDNLoginProvider(make_parser_config("csdn"), client=client)
        challenge = await provider.create_qr_challenge()
        waiting = await provider.poll_qr_status(challenge.session_key)
        scanned = await provider.poll_qr_status(challenge.session_key)
        success = await provider.poll_qr_status(challenge.session_key)

    assert waiting.state == LoginPollState.WAITING
    assert scanned.state == LoginPollState.SCANNED
    assert success.state == LoginPollState.SUCCESS
    lines = success.cookie_header.splitlines()
    assert lines[0] == "# Netscape HTTP Cookie File"
    assert set(lines[1:]) == {
        ".csdn.net\tTRUE\t/\tFALSE\t0\tUserToken\ttoken-secret",
        ".csdn.net\tTRUE\t/\tFALSE\t0\tUserNick\tAda",
        ".passport.csdn.net\tTRUE\t/\tFALSE\t0\tUserInfo\tprofile-secret",
    }
    assert "foreign" not in success.cookie_header


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("check_payload", "login_payload"),
    [
        ({"status": False, "code": "1071", "message": "二维码已失效"}, None),
        (
            {"status": True, "message": "success", "code": "0"},
            {"status": False, "code": "1071", "message": "二维码已失效"},
        ),
    ],
)
async def test_csdn_wechat_login_maps_expired(
    make_parser_config, check_payload, login_payload
):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/register/pc/wxapplets/createQrCode":
            return _wechat_challenge_response(request)
        if request.url.path == "/v1/register/pc/wxapplets/checkScan":
            return _json_response(request, check_payload)
        if request.url.path == "/v1/register/pc/wxapplets/doLogin":
            assert login_payload is not None
            return _json_response(request, login_payload)
        raise AssertionError(f"unexpected request: {request.method} {request.url}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = CSDNLoginProvider(make_parser_config("csdn"), client=client)
        challenge = await provider.create_qr_challenge()
        result = await provider.poll_qr_status(challenge.session_key)

    assert result.state == LoginPollState.EXPIRED


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("code", "error_type"),
    [("1232", PlatformLoginError), ("1233", PlatformVerificationRequired)],
)
async def test_csdn_wechat_login_maps_restricted_accounts(
    make_parser_config, code, error_type
):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/register/pc/wxapplets/createQrCode":
            return _wechat_challenge_response(request)
        if request.url.path == "/v1/register/pc/wxapplets/checkScan":
            return _json_response(
                request, {"status": True, "message": "success", "code": "0"}
            )
        if request.url.path == "/v1/register/pc/wxapplets/doLogin":
            return _json_response(
                request,
                {"status": False, "code": code, "message": "需要额外处理"},
            )
        raise AssertionError(f"unexpected request: {request.method} {request.url}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = CSDNLoginProvider(make_parser_config("csdn"), client=client)
        challenge = await provider.create_qr_challenge()
        with pytest.raises(error_type):
            await provider.poll_qr_status(challenge.session_key)


@pytest.mark.asyncio
async def test_csdn_app_login_selected_by_config(make_parser_config):
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_app_challenge_response)
    ) as client:
        provider = CSDNLoginProvider(
            make_parser_config("csdn", login_type="app"), client=client
        )
        challenge = await provider.create_qr_challenge()

    assert challenge.session_key == f"app:{APP_TOKEN}"
    assert challenge.image_bytes.startswith(b"\x89PNG\r\n\x1a\n")
    assert _decode_qr_png(challenge.image_bytes) == APP_QR_URL
    assert challenge.expires_in_seconds == 300


@pytest.mark.asyncio
async def test_csdn_app_login_polls_scan_confirm_and_saves_cookies(
    make_parser_config,
):
    poll_codes = iter([0, 1, 2])

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/api/app/scan/createAppScan":
            return _app_challenge_response(request)
        if request.url.path == "/v1/api/app/scan/webRefreshToken":
            _csrf_headers(request)
            assert json.loads(request.content) == {"token": APP_TOKEN}
            code = next(poll_codes)
            headers = []
            if code == 2:
                headers = [
                    (
                        "Set-Cookie",
                        "UserToken=app-token-secret; Domain=.csdn.net; Path=/",
                    ),
                    ("Set-Cookie", "UserNick=AppAda; Domain=.csdn.net; Path=/"),
                ]
            return _json_response(
                request,
                {
                    "code": "0",
                    "data": {
                        "code": code,
                        **(
                            {"redirectUrl": "https://www.csdn.net/"}
                            if code == 2
                            else {}
                        ),
                    },
                    "message": "success",
                    "status": True,
                },
                headers=headers,
            )
        raise AssertionError(f"unexpected request: {request.method} {request.url}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = CSDNLoginProvider(
            make_parser_config("csdn", login_type="app"), client=client
        )
        challenge = await provider.create_qr_challenge()
        waiting = await provider.poll_qr_status(challenge.session_key)
        scanned = await provider.poll_qr_status(challenge.session_key)
        success = await provider.poll_qr_status(challenge.session_key)

    assert waiting.state == LoginPollState.WAITING
    assert scanned.state == LoginPollState.SCANNED
    assert success.state == LoginPollState.SUCCESS
    lines = success.cookie_header.splitlines()
    assert lines[0] == "# Netscape HTTP Cookie File"
    assert set(lines[1:]) == {
        ".csdn.net\tTRUE\t/\tFALSE\t0\tUserToken\tapp-token-secret",
        ".csdn.net\tTRUE\t/\tFALSE\t0\tUserNick\tAppAda",
    }


@pytest.mark.asyncio
async def test_csdn_app_login_maps_expired_and_rejected(make_parser_config):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/api/app/scan/createAppScan":
            return _app_challenge_response(request)
        assert request.url.path == "/v1/api/app/scan/webRefreshToken"
        return _json_response(
            request,
            {"code": "0", "data": {"code": 4}, "message": "success", "status": True},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = CSDNLoginProvider(
            make_parser_config("csdn", login_type="app"), client=client
        )
        challenge = await provider.create_qr_challenge()
        expired = await provider.poll_qr_status(challenge.session_key)

    assert expired.state == LoginPollState.EXPIRED


@pytest.mark.asyncio
async def test_csdn_get_current_user(make_parser_config):
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return _json_response(
            request,
            {
                "status": True,
                "data": {"username": "ada", "nickname": "Ada"},
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = CSDNLoginProvider(make_parser_config("csdn"), client=client)
        user = await provider.get_current_user("UserToken=valid-token; UserNick=Ada")

    assert user == PlatformUser(user_id="ada", display_name="Ada")
    assert len(seen) == 1
    request = seen[0]
    assert request.url == httpx.URL(
        "https://passport.csdn.net/v1/api/check/userstatus"
    )
    assert request.headers["Cookie"] == "UserToken=valid-token; UserNick=Ada"


@pytest.mark.asyncio
async def test_csdn_get_current_user_rejects_anonymous(make_parser_config):
    def handler(request: httpx.Request) -> httpx.Response:
        return _json_response(request, {"status": False})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = CSDNLoginProvider(make_parser_config("csdn"), client=client)
        with pytest.raises(CSDNCredentialsRejected):
            await provider.get_current_user("UserToken=invalid")


@pytest.mark.asyncio
async def test_csdn_get_current_user_reads_profile_from_cookies(make_parser_config):
    def handler(request: httpx.Request) -> httpx.Response:
        return _json_response(request, {"status": True})

    cookie = (
        "UserToken=valid-token; UserNick=%E8%8A%B1; "
        "UserName=2404_87801549; UN=2404_87801549"
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = CSDNLoginProvider(make_parser_config("csdn"), client=client)
        user = await provider.get_current_user(cookie)

    assert user == PlatformUser(user_id="2404_87801549", display_name="花")


@pytest.mark.asyncio
async def test_csdn_login_check_rejects_incomplete_cookie(make_parser):
    parser = make_parser(CSDNParser)
    assert await parser.check_login("UserNick=Ada") is False
    assert await parser.check_login("UserToken=") is False


@pytest.mark.asyncio
async def test_csdn_login_check_accepts_netscape_cookies(
    make_parser, monkeypatch
):
    seen = []

    async def fake_get_current_user(self, cookie_header):
        seen.append(cookie_header)
        return PlatformUser(user_id="ada", display_name="Ada")

    monkeypatch.setattr(
        CSDNLoginProvider, "get_current_user", fake_get_current_user
    )
    parser = make_parser(CSDNParser)
    raw = "\n".join(
        (
            "# Netscape HTTP Cookie File",
            ".csdn.net\tTRUE\t/\tFALSE\t0\tUserToken\tvalid-token",
            ".csdn.net\tTRUE\t/\tFALSE\t0\tUserNick\tAda",
        )
    )

    assert await parser.check_login(raw) is True
    assert seen == ["UserToken=valid-token; UserNick=Ada"]


@pytest.mark.asyncio
async def test_csdn_login_check_only_sends_matching_scoped_cookies(
    make_parser, monkeypatch
):
    seen = []

    async def fake_get_current_user(self, cookie_header):
        seen.append(cookie_header)
        return PlatformUser(user_id="ada", display_name="Ada")

    monkeypatch.setattr(
        CSDNLoginProvider, "get_current_user", fake_get_current_user
    )
    parser = make_parser(CSDNParser)
    raw = "\n".join(
        (
            "# Netscape HTTP Cookie File",
            ".csdn.net\tTRUE\t/\tFALSE\t0\tUserToken\tvalid-token",
            ".csdn.net\tTRUE\t/\tFALSE\t0\tUserNick\tAda",
            (
                "passport.csdn.net\tFALSE\t/\tFALSE\t0\t"
                "PassportOnly\tpassport-secret"
            ),
            (
                "passport.csdn.net\tFALSE\t/other\tFALSE\t0\t"
                "WrongPath\twrong-path-secret"
            ),
            "blog.csdn.net\tFALSE\t/\tFALSE\t0\tBlogOnly\tblog-secret",
            "example.com\tTRUE\t/\tFALSE\t0\tForeign\tforeign-secret",
        )
    )

    assert await parser.check_login(raw) is True
    assert len(seen) == 1
    assert set(seen[0].split("; ")) == {
        "UserToken=valid-token",
        "UserNick=Ada",
        "PassportOnly=passport-secret",
    }


@pytest.mark.asyncio
async def test_csdn_login_check_returns_none_when_inconclusive(
    make_parser, monkeypatch
):
    async def fake_get_current_user(self, cookie_header):
        return None

    monkeypatch.setattr(
        CSDNLoginProvider, "get_current_user", fake_get_current_user
    )
    parser = make_parser(CSDNParser)
    assert await parser.check_login("UserToken=valid-token") is None


@pytest.mark.asyncio
async def test_csdn_create_rejects_untrusted_app_qr_url(make_parser_config):
    def handler(request: httpx.Request) -> httpx.Response:
        return _json_response(
            request,
            {
                "code": "0",
                "data": {
                    "code": 0,
                    "url": "https://evil.example/v1/api/app/scan/login/app-token_1",
                    "token": APP_TOKEN,
                },
                "message": "success",
                "status": True,
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = CSDNLoginProvider(
            make_parser_config("csdn", login_type="app"), client=client
        )
        with pytest.raises(PlatformLoginError, match="二维码地址"):
            await provider.create_qr_challenge()


@pytest.mark.asyncio
async def test_csdn_create_rejects_invalid_wechat_qr_data(make_parser_config):
    def handler(request: httpx.Request) -> httpx.Response:
        return _json_response(
            request,
            {
                "status": True,
                "message": "success",
                "code": "0",
                "data": {
                    "qrCodeUrl": "data:image/png;base64,bm90LWEtcG5n",
                    "sceneId": SCENE_ID,
                },
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = CSDNLoginProvider(make_parser_config("csdn"), client=client)
        with pytest.raises(PlatformLoginError, match="二维码响应无效"):
            await provider.create_qr_challenge()


@pytest.mark.asyncio
async def test_csdn_requests_include_configured_cookies(
    make_parser, http, body_response
):
    parser = make_parser(CSDNParser, cookies="UserToken=abc; UserNick=Ada")
    parser.cfg.collection.max_comments = 1
    http.get.side_effect = [
        body_response('{"result_vos": []}'),
    ]
    assert await parser.search("python") == []
    assert http.get.call_args.kwargs["headers"]["Cookie"] == (
        "UserToken=abc; UserNick=Ada"
    )

    http.get.side_effect = [
        body_response(
            '<h1 id="articleContentId">Title</h1>'
            '<div id="content_views"><p>Body</p></div>'
        )
    ]
    http.request.side_effect = [
        body_response('{"code": 200, "data": {"count": 0, "list": []}}')
    ]
    url = "https://blog.csdn.net/ada/article/details/12345"
    await parser.parse(*parser.search_url(url))
    assert http.get.call_args.kwargs["headers"] == {
        "Cookie": "UserToken=abc; UserNick=Ada"
    }
    comment_call = http.request.call_args
    assert comment_call.kwargs["headers"] == {
        "Referer": url,
        "Cookie": "UserToken=abc; UserNick=Ada",
    }


@pytest.mark.asyncio
async def test_csdn_requests_only_send_matching_scoped_cookies(
    make_parser, http, body_response
):
    raw = "\n".join(
        (
            "# Netscape HTTP Cookie File",
            ".csdn.net\tTRUE\t/\tFALSE\t0\tUserToken\tvalid-token",
            ".csdn.net\tTRUE\t/\tFALSE\t0\tUserNick\tAda",
            (
                "passport.csdn.net\tFALSE\t/\tFALSE\t0\t"
                "PassportOnly\tpassport-secret"
            ),
            "so.csdn.net\tFALSE\t/\tFALSE\t0\tSearchOnly\tsearch-secret",
            (
                "so.csdn.net\tFALSE\t/other\tFALSE\t0\t"
                "WrongPath\twrong-path-secret"
            ),
            "blog.csdn.net\tFALSE\t/\tFALSE\t0\tBlogOnly\tblog-secret",
            (
                "blog.csdn.net\tFALSE\t/phoenix\tFALSE\t0\t"
                "CommentOnly\tcomment-secret"
            ),
            "example.com\tTRUE\t/\tFALSE\t0\tForeign\tforeign-secret",
        )
    )
    parser = make_parser(CSDNParser, cookies=raw)
    parser.cfg.collection.max_comments = 1

    http.get.side_effect = [body_response('{"result_vos": []}')]
    assert await parser.search("python") == []
    assert set(http.get.call_args.kwargs["headers"]["Cookie"].split("; ")) == {
        "UserToken=valid-token",
        "UserNick=Ada",
        "SearchOnly=search-secret",
    }

    http.get.side_effect = [
        body_response(
            '<h1 id="articleContentId">Title</h1>'
            '<div id="content_views"><p>Body</p></div>'
        )
    ]
    http.request.side_effect = [
        body_response('{"code": 200, "data": {"count": 0, "list": []}}')
    ]
    url = "https://blog.csdn.net/ada/article/details/12345"
    await parser.parse(*parser.search_url(url))
    assert set(http.get.call_args.kwargs["headers"]["Cookie"].split("; ")) == {
        "UserToken=valid-token",
        "UserNick=Ada",
        "BlogOnly=blog-secret",
    }
    assert set(
        http.request.call_args.kwargs["headers"]["Cookie"].split("; ")
    ) == {
        "UserToken=valid-token",
        "UserNick=Ada",
        "BlogOnly=blog-secret",
        "CommentOnly=comment-secret",
    }
