"""Exercise TapTap QR login."""

import re
from io import BytesIO
from urllib.parse import parse_qs

import httpx
import pytest
from PIL import Image

from data.plugins.astrbot_plugin_parser.core.login.base import (
    LoginPollState,
    PlatformLoginError,
    PlatformUser,
)
from data.plugins.astrbot_plugin_parser.core.login.qr import QRLogin
from data.plugins.astrbot_plugin_parser.core.parsers import TapTapParser
from data.plugins.astrbot_plugin_parser.core.parsers.taptap.login import (
    TapTapCredentialsRejected,
    TapTapLogin,
    TapTapLoginProvider,
)

DEVICE_CODE = "device-code-123"
QR_URL = "https://accounts.taptap.cn/device?qrcode=1&user_code=abc12"
SESSION_ID = "11111111-1111-4111-8111-111111111111"
SESSION_KEY = f"{SESSION_ID}:{DEVICE_CODE}"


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
                    (left + col * box_size + box_size // 2,
                     top + row * box_size + box_size // 2)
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
        stream = bytes(
            data_codewords[0::2] + data_codewords[1::2]
        )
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


def _start_response(request: httpx.Request) -> httpx.Response:
    assert request.method == "POST"
    assert request.url.host == "accounts.taptap.cn"
    assert request.url.path == "/api/device-code/get"
    assert request.url.params["X-UA"].startswith("V=1&PN=Accounts")
    assert request.headers["content-type"].startswith(
        "application/x-www-form-urlencoded"
    )
    body = parse_qs(request.content.decode())
    assert body["session_type"] == ["taptap"]
    assert re.fullmatch(
        r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}",
        body["session_id"][0],
    )
    return httpx.Response(
        200,
        request=request,
        json={
            "success": True,
            "data": {
                "device_code": DEVICE_CODE,
                "qrcode_url": QR_URL,
                "expires_in": 300,
                "interval": 1,
            },
        },
    )


def _poll_response(
    request: httpx.Request,
    error: str,
    *,
    session_id: str = SESSION_ID,
    device_code: str = DEVICE_CODE,
    interval: int | None = None,
) -> httpx.Response:
    assert request.method == "POST"
    assert request.url.path == "/api/device-code/login"
    body = parse_qs(request.content.decode())
    assert body == {
        "device_code": [device_code],
        "session_id": [session_id],
        "session_type": ["taptap"],
    }
    data = {"error": error}
    if interval is not None:
        data["interval"] = interval
    return httpx.Response(
        400,
        request=request,
        json={"success": False, "data": data},
    )


def _login_start_response(
    request: httpx.Request, login_session_id: str, state: str = "State123"
) -> httpx.Response:
    assert request.method == "GET"
    assert request.url.host == "www.taptap.cn"
    assert request.url.path == "/auth/login-by-accounts"
    assert request.url.params["session_id"] == login_session_id
    assert request.url.params["session_type"] == "taptap"
    assert request.url.params["show_type"] == "full"
    return httpx.Response(
        302,
        request=request,
        headers=[
            (
                "Location",
                "https://accounts.taptap.cn/authorize"
                "?client_id=wlL4e6uQdCa4nY69QS"
                "&redirect_uri=https%3A%2F%2Fwww.taptap.cn"
                "%2Fauth%2Fcallback-for-accounts"
                "&response_type=code&scope=public_profile"
                f"&session_id={login_session_id}"
                "&session_type=taptap&show_type=full"
                f"&state={state}",
            ),
            (
                "Set-Cookie",
                "TAPTAP_SESSION=anon-site-session; Path=/; HttpOnly; Secure",
            ),
            ("Set-Cookie", "XSRF-TOKEN=anon-xsrf; Path=/; Secure"),
        ],
    )


def _success_callback(request: httpx.Request) -> httpx.Response:
    assert request.url.host == "www.taptap.cn"
    assert request.url.path == "/auth/callback-for-accounts"
    assert request.headers["Cookie"].find(
        "TAPTAP_SESSION=anon-site-session"
    ) >= 0
    assert request.url.params["code"] == "code-123"
    assert request.url.params["state"] == "State123"
    return httpx.Response(
        302,
        request=request,
        headers=[
            ("Location", "https://www.taptap.cn/"),
            (
                "Set-Cookie",
                "TAPTAP_SESSION=site-session; Domain=www.taptap.cn; "
                "Path=/; HttpOnly",
            ),
            ("Set-Cookie", "XSRF-TOKEN=xsrf-secret; Domain=www.taptap.cn; Path=/"),
            ("Set-Cookie", "acw_tc=noise; Domain=.taptap.cn; Path=/"),
            ("Set-Cookie", "web_app_uuid=noise; Domain=.taptap.cn; Path=/"),
            (
                "Set-Cookie",
                "accounts_only=skip; Domain=accounts.taptap.cn; Path=/",
            ),
        ],
    )


def test_parser_exposes_qr_login(make_parser):
    parser = make_parser(TapTapParser)
    assert parser.login_flow.__func__ is QRLogin.run
    assert parser.check_login.__func__ is TapTapLogin.check


@pytest.mark.asyncio
async def test_taptap_qr_challenge_returns_valid_png(make_parser_config):
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["session_id"] = parse_qs(request.content.decode())["session_id"][0]
        return _start_response(request)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler)
    ) as client:
        provider = TapTapLoginProvider(make_parser_config("taptap"), client=client)
        challenge = await provider.create_qr_challenge()

    assert re.fullmatch(
        r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}",
        seen["session_id"],
    )
    assert challenge.session_key == f"{seen['session_id']}:{DEVICE_CODE}"
    assert challenge.expires_in_seconds == 300
    assert challenge.image_bytes.startswith(b"\x89PNG\r\n\x1a\n")
    assert _decode_qr_png(challenge.image_bytes) == QR_URL


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "state"),
    (
        ("authorization_pending", LoginPollState.WAITING),
        ("slow_down", LoginPollState.WAITING),
        ("authorization_waiting", LoginPollState.SCANNED),
        ("invalid_grant_code", LoginPollState.EXPIRED),
        ("access_denied", LoginPollState.EXPIRED),
    ),
)
async def test_taptap_poll_maps_device_code_states(
    make_parser_config, error, state
):
    session_id = "22222222-2222-4222-8222-222222222222"
    device_code = "poll-device-code-456"
    session_key = f"{session_id}:{device_code}"
    seen: list[dict[str, list[str]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(parse_qs(request.content.decode()))
        return _poll_response(
            request,
            error,
            session_id=session_id,
            device_code=device_code,
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler)
    ) as client:
        provider = TapTapLoginProvider(make_parser_config("taptap"), client=client)
        result = await provider.poll_qr_status(session_key)

    assert seen == [
        {
            "device_code": [device_code],
            "session_id": [session_id],
            "session_type": ["taptap"],
        }
    ]
    assert result.state is state
    assert result.cookie_header == ""


@pytest.mark.asyncio
async def test_taptap_poll_honors_slow_down_interval(make_parser_config):
    session_id = "33333333-3333-4333-8333-333333333333"
    device_code = "slow-device-code-789"
    session_key = f"{session_id}:{device_code}"
    errors = iter(["slow_down", "authorization_pending"])

    def handler(request: httpx.Request) -> httpx.Response:
        return _poll_response(
            request,
            next(errors),
            session_id=session_id,
            device_code=device_code,
            interval=7,
        )

    delays: list[float] = []

    async def fake_sleep(delay: float) -> None:
        delays.append(delay)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler)
    ) as client:
        provider = TapTapLoginProvider(make_parser_config("taptap"), client=client)
        provider._sleep = fake_sleep
        first = await provider.poll_qr_status(session_key)
        second = await provider.poll_qr_status(session_key)

    assert first.state is LoginPollState.WAITING
    assert second.state is LoginPollState.WAITING
    assert len(delays) == 1
    assert 6.0 < delays[0] <= 7.0


@pytest.mark.asyncio
async def test_taptap_poll_retries_transient_server_errors_with_bounded_backoff(
    make_parser_config,
):
    session_id = "44444444-4444-4444-8444-444444444444"
    device_code = "server-error-code"
    session_key = f"{session_id}:{device_code}"
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls <= 5:
            return httpx.Response(
                503,
                request=request,
                text="<html>Service Unavailable</html>",
            )
        return _poll_response(
            request,
            "authorization_pending",
            session_id=session_id,
            device_code=device_code,
        )

    delays: list[float] = []

    async def fake_sleep(delay: float) -> None:
        delays.append(delay)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler)
    ) as client:
        provider = TapTapLoginProvider(make_parser_config("taptap"), client=client)
        provider._sleep = fake_sleep
        results = [await provider.poll_qr_status(session_key) for _ in range(6)]

    assert calls == 6
    assert all(result.state is LoginPollState.WAITING for result in results)
    assert len(delays) == 5
    assert all(0 < delay <= 10.0 for delay in delays)
    assert delays == sorted(delays)


@pytest.mark.asyncio
async def test_taptap_qr_success_exchanges_accounts_session_for_site_cookies(
    make_parser_config,
):
    seen = {}
    login_session = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/device-code/login":
            return httpx.Response(
                200,
                request=request,
                headers=[
                    (
                        "Set-Cookie",
                        "accounts_session=acc-secret; "
                        "Domain=accounts.taptap.cn; Path=/",
                    )
                ],
                json={"success": True, "data": {}},
            )
        if request.url.path == "/auth/login-by-accounts":
            login_session["id"] = request.url.params["session_id"]
            return _login_start_response(request, login_session["id"])
        if request.url.path == "/api/oauth2/auth/v2":
            assert request.method == "GET"
            assert request.url.host == "accounts.taptap.cn"
            assert request.url.params["client_id"] == (
                TapTapLoginProvider.CLIENT_ID
            )
            assert request.url.params["redirect_uri"] == (
                TapTapLoginProvider.CALLBACK_URL
            )
            assert request.url.params["session_id"] == login_session["id"]
            assert request.url.params["state"] == "State123"
            assert request.url.params["session_type"] == "taptap"
            assert "client_id=" in request.url.params["parameters"]
            assert request.url.params["X-UA"].startswith("V=1&PN=Accounts")
            assert "accounts_session=acc-secret" in request.headers["Cookie"]
            return httpx.Response(
                200,
                request=request,
                json={
                    "success": True,
                    "data": {
                        "redirect_uri": (
                            "https://www.taptap.cn/auth/callback-for-accounts"
                            "?code=code-123&state=State123"
                        )
                    },
                },
            )
        if request.url.path == "/auth/callback-for-accounts":
            return _success_callback(request)
        raise AssertionError(f"unexpected request: {request.method} {request.url}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = TapTapLoginProvider(make_parser_config("taptap"), client=client)
        result = await provider.poll_qr_status(SESSION_KEY)

    assert seen == {}
    assert result.state is LoginPollState.SUCCESS
    assert "TAPTAP_SESSION=site-session" in result.cookie_header
    assert "XSRF-TOKEN=xsrf-secret" in result.cookie_header
    assert "anon-site-session" not in result.cookie_header
    assert "acw_tc" not in result.cookie_header
    assert "web_app_uuid" not in result.cookie_header
    assert "accounts_only" not in result.cookie_header
    assert "accounts_session" not in result.cookie_header


@pytest.mark.asyncio
async def test_taptap_qr_rejects_unchanged_anonymous_site_session(make_parser_config):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/device-code/login":
            return httpx.Response(200, request=request, json={"success": True})
        if request.url.path == "/auth/login-by-accounts":
            return _login_start_response(
                request, request.url.params["session_id"]
            )
        if request.url.path == "/api/oauth2/auth/v2":
            return httpx.Response(
                200,
                request=request,
                json={
                    "success": True,
                    "data": {
                        "redirect_uri": (
                            "https://www.taptap.cn/auth/callback-for-accounts"
                            "?code=code-123&state=State123"
                        )
                    },
                },
            )
        if request.url.path == "/auth/callback-for-accounts":
            assert request.url.host == "www.taptap.cn"
            return httpx.Response(
                302,
                request=request,
                headers=[("Location", "https://www.taptap.cn/")],
            )
        raise AssertionError(f"unexpected request: {request.method} {request.url}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = TapTapLoginProvider(make_parser_config("taptap"), client=client)
        with pytest.raises(PlatformLoginError, match="登录态换取失败"):
            await provider.poll_qr_status(SESSION_KEY)


@pytest.mark.asyncio
async def test_taptap_qr_success_confirms_first_party_oauth_when_required(
    make_parser_config,
):
    seen = {}
    login_session = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/device-code/login":
            return httpx.Response(200, request=request, json={"success": True})
        if request.url.path == "/auth/login-by-accounts":
            login_session["id"] = request.url.params["session_id"]
            return _login_start_response(request, login_session["id"])
        if request.url.path == "/api/oauth2/auth/v2":
            seen["state"] = request.url.params["state"]
            return httpx.Response(
                200,
                request=request,
                json={
                    "success": True,
                    "data": {
                        "grant_type": "authorization_code",
                        "client": {"id": "client-123"},
                        "continuation_code": "continuation-123",
                        "scopes": [
                            {"scope": "public_profile", "allowed": True}
                        ],
                    },
                },
            )
        if request.url.path == "/api/oauth2/approve/v2":
            assert request.method == "POST"
            body = parse_qs(request.content.decode())
            assert body["grant_type"] == ["authorization_code"]
            assert body["client_id"] == ["client-123"]
            assert body["continuation_code"] == ["continuation-123"]
            assert body["session_id"] == [login_session["id"]]
            assert body["session_type"] == ["taptap"]
            assert body["scopes"] == ["public_profile"]
            assert f"state={seen['state']}" in body["parameters"][0]
            return httpx.Response(
                200,
                request=request,
                json={
                    "success": True,
                    "data": {
                        "redirect_uri": (
                            "https://www.taptap.cn/auth/callback-for-accounts"
                            f"?code=code-123&state={seen['state']}"
                        )
                    },
                },
            )
        if request.url.path == "/auth/callback-for-accounts":
            return _success_callback(request)
        raise AssertionError(f"unexpected request: {request.method} {request.url}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = TapTapLoginProvider(make_parser_config("taptap"), client=client)
        result = await provider.poll_qr_status(SESSION_KEY)

    assert result.state is LoginPollState.SUCCESS
    assert "TAPTAP_SESSION=site-session" in result.cookie_header


@pytest.mark.asyncio
async def test_taptap_qr_rejects_untrusted_qr_url_without_leaking_code(
    make_parser_config,
):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            request=request,
            json={
                "success": True,
                "data": {
                    "device_code": "secret-device-code",
                    "qrcode_url": "https://evil.example/qr.png",
                    "expires_in": 300,
                },
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = TapTapLoginProvider(make_parser_config("taptap"), client=client)
        with pytest.raises(PlatformLoginError, match="无效的二维码") as exc_info:
            await provider.create_qr_challenge()

    assert "secret-device-code" not in str(exc_info.value)
    assert "evil.example" not in str(exc_info.value)


@pytest.mark.asyncio
async def test_taptap_get_current_user_parses_profile(make_parser_config):
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "www.taptap.cn"
        assert request.url.path == "/webapiv2/account-profile/v1/me"
        assert request.url.params["X-UA"].startswith("V=1&PN=WebApp")
        seen["cookie"] = request.headers["Cookie"]
        return httpx.Response(
            200,
            request=request,
            json={
                "success": True,
                "data": {"user": {"id": 12345, "name": "Tester"}},
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = TapTapLoginProvider(make_parser_config("taptap"), client=client)
        user = await provider.get_current_user("site_session=site-secret")

    assert seen["cookie"] == "site_session=site-secret"
    assert user == PlatformUser(user_id="12345", display_name="Tester")


@pytest.mark.asyncio
async def test_taptap_get_current_user_rejects_missing_profile(make_parser_config):
    assert TapTapLoginProvider._parse_user({}) is None
    assert TapTapLoginProvider._parse_user({"user": {}}) is None

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            request=request,
            json={"success": True, "data": {}},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = TapTapLoginProvider(make_parser_config("taptap"), client=client)
        user = await provider.get_current_user("TAPTAP_SESSION=site-secret")

    assert user is None


@pytest.mark.asyncio
@pytest.mark.parametrize("error", ["access_denied", "unauthenticated"])
async def test_taptap_get_current_user_rejects_403_auth_error(
    make_parser_config, error
):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            403,
            request=request,
            json={"success": False, "data": {"error": error}},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = TapTapLoginProvider(make_parser_config("taptap"), client=client)
        with pytest.raises(TapTapCredentialsRejected):
            await provider.get_current_user("TAPTAP_SESSION=expired")


@pytest.mark.asyncio
async def test_taptap_get_current_user_403_non_auth_error_is_inconclusive(
    make_parser_config,
):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            403,
            request=request,
            json={"success": False, "data": {"error": "rate_limited"}},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = TapTapLoginProvider(make_parser_config("taptap"), client=client)
        with pytest.raises(httpx.HTTPStatusError):
            await provider.get_current_user("TAPTAP_SESSION=site-secret")


@pytest.mark.asyncio
async def test_taptap_get_current_user_rejects_expired_cookie(
    make_parser_config,
):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            401,
            request=request,
            json={
                "success": False,
                "data": {"error": "access_denied", "msg": "未认证"},
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = TapTapLoginProvider(make_parser_config("taptap"), client=client)
        with pytest.raises(TapTapCredentialsRejected):
            await provider.get_current_user("site_session=expired")


@pytest.mark.asyncio
async def test_taptap_login_check_rejects_empty_cookie(make_parser):
    parser = make_parser(TapTapParser)

    assert await parser.check_login("") is False
    assert await parser.check_login("invalid") is False
    assert await parser.check_login("XSRF-TOKEN=only-xsrf") is False


@pytest.mark.asyncio
async def test_taptap_login_check_accepts_netscape_cookies(
    make_parser, monkeypatch
):
    seen = []

    async def fake_get_current_user(self, cookie_header):
        seen.append(cookie_header)
        return PlatformUser(user_id="12345", display_name="测试用户")

    monkeypatch.setattr(
        TapTapLoginProvider, "get_current_user", fake_get_current_user
    )
    parser = make_parser(TapTapParser)
    raw = (
        "# Netscape HTTP Cookie File\n"
        "www.taptap.cn\tFALSE\t/\tTRUE\t0\tTAPTAP_SESSION\tsite-session\n"
    )

    assert await parser.check_login(raw) is True
    assert seen == ["TAPTAP_SESSION=site-session"]


@pytest.mark.asyncio
async def test_taptap_login_check_returns_false_on_explicit_rejection(
    make_parser, monkeypatch
):
    async def fake_get_current_user(self, cookie_header):
        raise TapTapCredentialsRejected("expired")

    monkeypatch.setattr(
        TapTapLoginProvider, "get_current_user", fake_get_current_user
    )
    parser = make_parser(TapTapParser)

    assert await parser.check_login("TAPTAP_SESSION=expired") is False
