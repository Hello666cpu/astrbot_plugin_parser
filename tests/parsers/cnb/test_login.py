"""Exercise CNB website QR login."""

import json

import httpx
import pytest

from data.plugins.astrbot_plugin_parser.core.login.base import (
    LoginPollState,
    PlatformLoginError,
    PlatformUser,
)
from data.plugins.astrbot_plugin_parser.core.login.qr import (
    QRLogin,
    render_login_qr_png,
)
from data.plugins.astrbot_plugin_parser.core.models import LoginEvent, LoginStatus
from data.plugins.astrbot_plugin_parser.core.parsers.cnb import CNBParser
from data.plugins.astrbot_plugin_parser.core.parsers.cnb.login import (
    CNBCredentialsRejected,
    CNBLogin,
    CNBLoginProvider,
)

STATE = (
    "9kFeuBKhGLnkshGiMyKcoKH3aBO2oZN4gKoWWrMraqpzc7NZW7Jry6LxabOXgBGY"
    "oRswixmYi5myKLMyiB"
)
UUID = "6a319050-964b-450d-82e1-e775f134dbb1"
BIND_COOKIE = "__Host-cnb_login_bind"
BIND_VALUE = "bind-cookie-value"


def _json_response(request: httpx.Request, payload: dict, **kwargs) -> httpx.Response:
    return httpx.Response(200, request=request, json=payload, **kwargs)


def _challenge_response(request: httpx.Request) -> httpx.Response:
    assert request.method == "GET"
    assert request.url == httpx.URL("https://cnb.cool/login/state")
    assert request.headers["Accept"] == "application/json"
    assert request.headers["User-Agent"].startswith("Mozilla/5.0")
    return _json_response(
        request,
        {"state": STATE, "uuid": UUID},
        headers=[
            (
                "Set-Cookie",
                f"{BIND_COOKIE}={BIND_VALUE}; Path=/; Max-Age=600; "
                "HttpOnly; Secure; SameSite=Lax",
            )
        ],
    )


@pytest.mark.asyncio
async def test_parser_exposes_qr_login(make_parser):
    parser = make_parser(CNBParser)
    assert parser.platform.name == "cnb"
    assert parser.platform.display_name == "CNB"
    assert parser.login_flow.__func__ is CNBLogin.run
    assert parser.check_login.__func__ is CNBLogin.check


@pytest.mark.asyncio
async def test_cnb_login_adds_platform_status_messages(
    make_parser_config, monkeypatch
):
    async def fake_run(self):
        yield LoginEvent(LoginStatus.QR_READY, qr_code=b"qr")
        yield LoginEvent(LoginStatus.SCANNED)
        yield LoginEvent(LoginStatus.FAILED, message="failed")

    monkeypatch.setattr(QRLogin, "run", fake_run)
    flow = CNBLogin(make_parser_config("cnb"), CNBLoginProvider)
    events = [event async for event in flow.run()]

    assert events[0].status is LoginStatus.QR_READY
    assert events[0].qr_code == b"qr"
    assert events[0].message == "请使用手机微信 App 扫码验证"
    assert events[1].status is LoginStatus.SCANNED
    assert events[1].message == "已扫码，请在手机微信 App 中确认"
    assert events[2].message == "failed"


@pytest.mark.asyncio
async def test_cnb_login_creates_challenge_with_bound_ticket(make_parser_config):
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_challenge_response)
    ) as client:
        provider = CNBLoginProvider(make_parser_config("cnb"), client=client)
        challenge = await provider.create_qr_challenge()

    ticket_url = f"https://cnb.cool/login/wx/jump?ticket={STATE}"
    assert challenge.session_key == f"{STATE}:{UUID}"
    assert challenge.image_bytes == render_login_qr_png(ticket_url)
    assert challenge.expires_in_seconds == 600
    assert provider._has_binding_cookie()


@pytest.mark.asyncio
async def test_cnb_login_polls_scan_confirm_and_saves_cookies(make_parser_config):
    stages = iter(
        [
            {
                "nickName": "",
                "avatar": "",
                "confirmed": False,
                "isExpired": False,
            },
            {
                "nickName": "Ada",
                "avatar": "https://cnb.cool/avatar.png",
                "confirmed": False,
                "isExpired": False,
            },
            {
                "nickName": "Ada",
                "avatar": "https://cnb.cool/avatar.png",
                "confirmed": True,
                "isExpired": False,
            },
        ]
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/login/state":
            return _challenge_response(request)
        assert request.url.path == f"/login/state/{STATE}"
        assert request.url.params["uuid"] == UUID
        assert f"{BIND_COOKIE}={BIND_VALUE}" in request.headers["Cookie"]
        body = next(stages)
        headers = []
        if body["confirmed"]:
            headers = [
                (
                    "Set-Cookie",
                    "cnb_session=session-secret; Path=/; HttpOnly; Secure",
                ),
                ("Set-Cookie", "csrftoken=csrf-secret; Path=/; Secure"),
            ]
        return _json_response(request, body, headers=headers)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = CNBLoginProvider(make_parser_config("cnb"), client=client)
        challenge = await provider.create_qr_challenge()
        client.cookies.set("foreign", "skip", domain="example.com", path="/")
        assert any(
            cookie.name == "foreign" and cookie.value == "skip"
            for cookie in client.cookies.jar
        )
        waiting = await provider.poll_qr_status(challenge.session_key)
        scanned = await provider.poll_qr_status(challenge.session_key)
        success = await provider.poll_qr_status(challenge.session_key)
        assert any(
            cookie.name == "foreign" and cookie.value == "skip"
            for cookie in client.cookies.jar
        )

    assert waiting.state == LoginPollState.WAITING
    assert scanned.state == LoginPollState.SCANNED
    assert success.state == LoginPollState.SUCCESS
    assert set(success.cookie_header.split("; ")) == {
        f"{BIND_COOKIE}={BIND_VALUE}",
        "cnb_session=session-secret",
        "csrftoken=csrf-secret",
    }
    assert "foreign" not in success.cookie_header


@pytest.mark.asyncio
async def test_cnb_login_requires_confirmed_session_cookie(make_parser_config):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/login/state":
            return _challenge_response(request)
        return _json_response(
            request,
            {
                "nickName": "Ada",
                "avatar": "",
                "confirmed": True,
                "isExpired": False,
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = CNBLoginProvider(make_parser_config("cnb"), client=client)
        challenge = await provider.create_qr_challenge()
        with pytest.raises(PlatformLoginError, match="缺少有效登录凭据"):
            await provider.poll_qr_status(challenge.session_key)


@pytest.mark.asyncio
async def test_cnb_login_maps_expired_and_invalid_state(make_parser_config):
    mode = {"kind": "expired"}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/login/state":
            return _challenge_response(request)
        if mode["kind"] == "invalid":
            return httpx.Response(
                400,
                request=request,
                json={"errcode": 3, "errmsg": "state is invalid."},
            )
        return _json_response(
            request,
            {
                "nickName": "",
                "avatar": "",
                "confirmed": False,
                "isExpired": True,
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = CNBLoginProvider(make_parser_config("cnb"), client=client)
        challenge = await provider.create_qr_challenge()
        expired = await provider.poll_qr_status(challenge.session_key)
        mode["kind"] = "invalid"
        invalid = await provider.poll_qr_status(challenge.session_key)

    assert expired.state == LoginPollState.EXPIRED
    assert invalid.state == LoginPollState.EXPIRED


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "body", "match"),
    [
        (400, {"errcode": 10002, "errmsg": "banned"}, "封禁"),
        (400, {"errcode": 5000, "errmsg": "upstream unavailable"}, "upstream"),
        (
            200,
            {"error": {"code": 10002, "message": "user banned"}},
            "封禁",
        ),
        (
            200,
            {"error": {"code": 9999, "message": "login rejected"}},
            "login rejected",
        ),
    ],
)
async def test_cnb_login_surfaces_poll_errors(
    make_parser_config, status, body, match
):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/login/state":
            return _challenge_response(request)
        return httpx.Response(status, request=request, json=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = CNBLoginProvider(make_parser_config("cnb"), client=client)
        challenge = await provider.create_qr_challenge()
        with pytest.raises(PlatformLoginError, match=match):
            await provider.poll_qr_status(challenge.session_key)


@pytest.mark.asyncio
async def test_cnb_login_keeps_waiting_on_transient_poll_errors(make_parser_config):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/login/state":
            return _challenge_response(request)
        return httpx.Response(
            502,
            request=request,
            json={"errcode": 5000, "errmsg": "bad gateway"},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = CNBLoginProvider(make_parser_config("cnb"), client=client)
        challenge = await provider.create_qr_challenge()
        result = await provider.poll_qr_status(challenge.session_key)

    assert result.state == LoginPollState.WAITING


@pytest.mark.asyncio
async def test_cnb_login_waiting_on_poll_network_error(make_parser_config):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/login/state":
            return _challenge_response(request)
        raise httpx.ConnectError("offline", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = CNBLoginProvider(make_parser_config("cnb"), client=client)
        challenge = await provider.create_qr_challenge()
        result = await provider.poll_qr_status(challenge.session_key)

    assert result.state == LoginPollState.WAITING


@pytest.mark.asyncio
async def test_cnb_login_challenge_surfaces_network_error(make_parser_config):
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("offline", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = CNBLoginProvider(make_parser_config("cnb"), client=client)
        with pytest.raises(PlatformLoginError, match="请求失败"):
            await provider.create_qr_challenge()


@pytest.mark.asyncio
async def test_cnb_login_rejects_missing_binding_cookie(make_parser_config):
    def handler(request: httpx.Request) -> httpx.Response:
        return _json_response(request, {"state": STATE, "uuid": UUID})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = CNBLoginProvider(make_parser_config("cnb"), client=client)
        with pytest.raises(PlatformLoginError, match="初始化失败"):
            await provider.create_qr_challenge()


@pytest.mark.asyncio
async def test_cnb_login_rejects_invalid_challenge_response(make_parser_config):
    def handler(request: httpx.Request) -> httpx.Response:
        return _json_response(
            request,
            {"state": "../login/state", "uuid": UUID},
            headers=[("Set-Cookie", f"{BIND_COOKIE}={BIND_VALUE}; Path=/; Secure")],
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = CNBLoginProvider(make_parser_config("cnb"), client=client)
        with pytest.raises(PlatformLoginError, match="响应无效"):
            await provider.create_qr_challenge()


@pytest.mark.asyncio
async def test_cnb_get_current_user(make_parser_config):
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return _json_response(request, {"username": "ada", "nickname": "Ada"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = CNBLoginProvider(make_parser_config("cnb"), client=client)
        user = await provider.get_current_user(
            "cnb_session=session-secret; csrftoken=csrf-secret"
        )

    assert user == PlatformUser(user_id="ada", display_name="Ada")
    assert len(seen) == 1
    request = seen[0]
    assert request.url == httpx.URL("https://cnb.cool/user")
    assert request.headers["Cookie"] == (
        "cnb_session=session-secret; csrftoken=csrf-secret"
    )


@pytest.mark.asyncio
async def test_cnb_get_current_user_rejects_anonymous(make_parser_config):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            401,
            request=request,
            json={"errcode": 16, "errmsg": "用户未登录，该任务将不会运行。"},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = CNBLoginProvider(make_parser_config("cnb"), client=client)
        with pytest.raises(CNBCredentialsRejected):
            await provider.get_current_user("cnb_session=expired")


@pytest.mark.asyncio
async def test_cnb_get_current_user_reads_nested_profile_and_returns_none(
    make_parser_config,
):
    responses = iter(
        [
            {"data": {"username": "ada", "nickname": "Ada"}},
            {"username": "", "nickname": ""},
        ]
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return _json_response(request, next(responses))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = CNBLoginProvider(make_parser_config("cnb"), client=client)
        user = await provider.get_current_user("cnb_session=session-secret")
        empty = await provider.get_current_user("cnb_session=session-secret")

    assert user == PlatformUser(user_id="ada", display_name="Ada")
    assert empty is None


@pytest.mark.asyncio
async def test_cnb_login_check_validates_cookie_header_and_netscape(
    make_parser, monkeypatch
):
    seen: list[str] = []

    async def fake_get_current_user(self, cookie_header):
        seen.append(cookie_header)
        return PlatformUser(user_id="ada", display_name="Ada")

    monkeypatch.setattr(CNBLoginProvider, "get_current_user", fake_get_current_user)
    parser = make_parser(CNBParser)
    assert await parser.check_login("") is False
    assert await parser.check_login("cnb_session=") is False
    assert await parser.check_login("cnb_session=valid") is True
    raw = "\n".join(
        (
            "# Netscape HTTP Cookie File",
            ".cnb.cool\tTRUE\t/\tTRUE\t0\tcnb_session\tvalid",
            ".cnb.cool\tTRUE\t/\tTRUE\t0\tcsrftoken\tcsrf-secret",
            ".example.com\tTRUE\t/\tTRUE\t0\tforeign\tsecret",
            ".cnb.cool\tTRUE\t/\tTRUE\t1\texpired\texpired-secret",
            ".cnb.cool\tTRUE\t/admin\tTRUE\t0\tother_path\tpath-secret",
        )
    )
    assert await parser.check_login(raw) is True
    foreign_only = "\n".join(
        (
            "# Netscape HTTP Cookie File",
            ".example.com\tTRUE\t/\tTRUE\t0\tforeign\tsecret",
            ".cnb.cool\tTRUE\t/\tTRUE\t1\texpired\texpired-secret",
        )
    )
    assert await parser.check_login(foreign_only) is False

    assert seen == [
        "cnb_session=valid",
        "cnb_session=valid; csrftoken=csrf-secret",
    ]


@pytest.mark.asyncio
async def test_cnb_login_check_returns_false_for_rejected_and_none_for_unknown(
    make_parser, monkeypatch
):
    async def fake_rejected(self, cookie_header):
        raise CNBCredentialsRejected("CNB 登录态已失效。")

    monkeypatch.setattr(CNBLoginProvider, "get_current_user", fake_rejected)
    parser = make_parser(CNBParser)
    assert await parser.check_login("cnb_session=invalid") is False

    async def fake_unknown(self, cookie_header):
        return None

    monkeypatch.setattr(CNBLoginProvider, "get_current_user", fake_unknown)
    assert await parser.check_login("cnb_session=unknown") is None

    async def fake_transient(self, cookie_header):
        raise PlatformLoginError("CNB 登录服务请求失败，请稍后重试。")

    monkeypatch.setattr(CNBLoginProvider, "get_current_user", fake_transient)
    assert await parser.check_login("cnb_session=valid") is None
