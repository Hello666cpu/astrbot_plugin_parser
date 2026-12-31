"""Exercise Zhihu QR login."""

import asyncio
import json

import httpx
import pytest

from data.plugins.astrbot_plugin_parser.core.login.base import (
    LoginPollState,
    PlatformLoginError,
    PlatformVerificationRequired,
)
from data.plugins.astrbot_plugin_parser.core.login.qr import QRLogin
from data.plugins.astrbot_plugin_parser.core.models import LoginStatus
from data.plugins.astrbot_plugin_parser.core.parsers.zhihu import ZhihuParser
from data.plugins.astrbot_plugin_parser.core.parsers.zhihu.login import (
    ZhihuLoginProvider,
)


def test_parser_exposes_qr_login(make_parser):
    parser = make_parser(ZhihuParser)
    assert parser.login_flow is not None


def bootstrap_step(request: httpx.Request) -> httpx.Response | None:
    """Provide the anonymous cookies Zhihu sets before QR generation."""
    path = request.url.path
    if request.method == "GET" and path == "/signin":
        return httpx.Response(
            200,
            request=request,
            headers=[
                ("Set-Cookie", "_xsrf=xsrf-value; Domain=.zhihu.com; Path=/"),
            ],
            text="<html>signin</html>",
        )
    if request.method == "POST" and path == "/udid":
        assert json.loads(request.content) == {}
        return httpx.Response(
            200,
            request=request,
            headers=[
                ("Set-Cookie", "d_c0=dc0-value|123; Domain=.zhihu.com; Path=/"),
            ],
            text="device-id",
        )
    if request.method == "GET" and path == "/api/v3/oauth/captcha":
        assert request.url.params.get("lang") == "cn"
        return httpx.Response(
            200,
            request=request,
            headers=[
                (
                    "Set-Cookie",
                    "capsion_ticket=ticket-value; Domain=.zhihu.com; Path=/",
                ),
            ],
            json={"show_captcha": False},
        )
    return None


@pytest.mark.asyncio
async def test_zhihu_qr_login_creates_challenge_from_trusted_url(make_parser_config):
    requested_paths = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_paths.append(request.url.path)
        bootstrap = bootstrap_step(request)
        if bootstrap is not None:
            return bootstrap
        assert request.method == "POST"
        assert request.url.path == "/api/v3/account/api/login/qrcode"
        assert json.loads(request.content) == {}
        assert request.headers["x-xsrftoken"] == "xsrf-value"
        assert request.headers["x-requested-with"] == "fetch"
        assert request.headers["x-zse-93"] == "101_3_3.0"
        assert request.headers["x-zse-96"].startswith("2.0_")
        assert "x-du-bid" not in request.headers
        return httpx.Response(
            200,
            request=request,
            json={
                "token": "one-time-token",
                "link": "https://www.zhihu.com/account/scan/login",
                "expiresAt": 180,
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = ZhihuLoginProvider(make_parser_config("zhihu"), client=client)
        challenge = await provider.create_qr_challenge()

    assert challenge.session_key == "one-time-token"
    assert challenge.image_bytes.startswith(b"\x89PNG")
    assert challenge.expires_in_seconds == 180
    assert requested_paths == [
        "/signin",
        "/udid",
        "/api/v3/oauth/captcha",
        "/api/v3/account/api/login/qrcode",
    ]


@pytest.mark.asyncio
async def test_zhihu_qr_login_uses_configured_browser_identifier(make_parser_config):
    def handler(request: httpx.Request) -> httpx.Response:
        bootstrap = bootstrap_step(request)
        if bootstrap is not None:
            return bootstrap
        assert request.headers["x-du-bid"] == "browser-id"
        if request.method == "GET":
            assert request.url.path.endswith("/one-time-token/scan_info")
            return httpx.Response(200, request=request, json={"status": 1})
        return httpx.Response(
            200,
            request=request,
            json={
                "token": "one-time-token",
                "link": "https://www.zhihu.com/account/scan/login",
            },
        )

    config = make_parser_config("zhihu", cookies="x-du-bid=browser-id; z_c0=old")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = ZhihuLoginProvider(config, client=client)
        challenge = await provider.create_qr_challenge()
        assert (
            await provider.poll_qr_status(challenge.session_key)
        ).state == LoginPollState.SCANNED


@pytest.mark.asyncio
async def test_zhihu_qr_login_collects_only_expected_domain_cookies(make_parser_config):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/one-time-token/scan_info")
        return httpx.Response(
            200,
            request=request,
            headers=[
                (
                    "Set-Cookie",
                    "z_c0=session-secret; Domain=.zhihu.com; Path=/",
                ),
                (
                    "Set-Cookie",
                    "d_c0=device-secret; Domain=.zhihu.com; Path=/",
                ),
                (
                    "Set-Cookie",
                    "_xsrf=not-needed; Domain=.zhihu.com; Path=/",
                ),
            ],
            json={"accessToken": "must-not-save"},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        client.cookies.set("z_c0", "foreign-secret", domain="example.com")
        client.cookies.set("foreign", "must-not-save", domain="example.com")
        provider = ZhihuLoginProvider(make_parser_config("zhihu"), client=client)
        result = await provider.poll_qr_status("one-time-token")

    assert result.state == LoginPollState.SUCCESS
    assert result.cookie_header == "z_c0=session-secret; d_c0=device-secret"
    assert "_xsrf" not in result.cookie_header
    assert "foreign" not in result.cookie_header
    assert "must-not-save" not in result.cookie_header


@pytest.mark.asyncio
async def test_zhihu_qr_login_reports_verification_redirect(make_parser_config):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/signin"
        return httpx.Response(
            302,
            request=request,
            headers={
                "Location": "https://www.zhihu.com/account/unhuman?type=S6E3V1"
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = ZhihuLoginProvider(make_parser_config("zhihu"), client=client)
        with pytest.raises(PlatformVerificationRequired):
            await provider.create_qr_challenge()


@pytest.mark.asyncio
async def test_zhihu_qr_login_reports_rate_limit_from_signin(make_parser_config):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/signin"
        return httpx.Response(
            429,
            request=request,
            headers={"Retry-After": "60"},
            json={"error": "too many requests"},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = ZhihuLoginProvider(make_parser_config("zhihu"), client=client)
        with pytest.raises(PlatformLoginError, match="频繁") as exc_info:
            await provider.create_qr_challenge()
    assert not isinstance(exc_info.value, PlatformVerificationRequired)


@pytest.mark.asyncio
async def test_zhihu_qr_login_reports_rate_limit_from_bootstrap(make_parser_config):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/signin":
            return httpx.Response(200, request=request, text="<html>signin</html>")
        assert request.method == "POST" and request.url.path == "/udid"
        return httpx.Response(403, request=request, text="操作过于频繁，请稍后再试")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = ZhihuLoginProvider(make_parser_config("zhihu"), client=client)
        with pytest.raises(PlatformLoginError, match="频繁") as exc_info:
            await provider.create_qr_challenge()
    assert not isinstance(exc_info.value, PlatformVerificationRequired)


@pytest.mark.asyncio
async def test_zhihu_qr_login_reports_rate_limit_from_qr_request(make_parser_config):
    def handler(request: httpx.Request) -> httpx.Response:
        bootstrap = bootstrap_step(request)
        if bootstrap is not None:
            return bootstrap
        assert request.url.path == "/api/v3/account/api/login/qrcode"
        return httpx.Response(
            429,
            request=request,
            json={"error": {"message": "请求过于频繁"}},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = ZhihuLoginProvider(make_parser_config("zhihu"), client=client)
        with pytest.raises(PlatformLoginError, match="频繁") as exc_info:
            await provider.create_qr_challenge()
    assert not isinstance(exc_info.value, PlatformVerificationRequired)


@pytest.mark.asyncio
async def test_zhihu_qr_login_reports_plain_403_without_verification_prompt(
    make_parser_config,
):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/signin"
        return httpx.Response(403, request=request, text="<html>forbidden</html>")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = ZhihuLoginProvider(make_parser_config("zhihu"), client=client)
        with pytest.raises(PlatformLoginError, match="HTTP 403") as exc_info:
            await provider.create_qr_challenge()
    assert not isinstance(exc_info.value, PlatformVerificationRequired)


@pytest.mark.asyncio
async def test_zhihu_qr_login_keeps_verification_prompt_for_captcha_403(
    make_parser_config,
):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/signin"
        return httpx.Response(
            403,
            request=request,
            text='<html><div id="captcha"></div></html>',
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = ZhihuLoginProvider(make_parser_config("zhihu"), client=client)
        with pytest.raises(PlatformVerificationRequired):
            await provider.create_qr_challenge()


@pytest.mark.asyncio
async def test_zhihu_verification_completes_inside_plugin_page(make_parser_config):
    state = {"appeal_posted": False}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/signin":
            return httpx.Response(
                302,
                request=request,
                headers={
                    "Location": "https://www.zhihu.com/account/unhuman"
                    "?type=S6E3V1&session=abc12345"
                },
            )
        if path == "/udid":
            return httpx.Response(
                200,
                request=request,
                headers=[
                    ("Set-Cookie", "d_c0=dc0-value|123; Domain=.zhihu.com; Path=/")
                ],
                text="device-id",
            )
        if path == "/api/v3/oauth/captcha":
            return httpx.Response(
                200,
                request=request,
                headers=[
                    ("Set-Cookie", "_xsrf=xsrf-value; Domain=.zhihu.com; Path=/")
                ],
                json={"show_captcha": False},
            )
        if path == "/api/v4/anticrawl/new_captcha_appeal":
            if request.method == "POST":
                assert json.loads(request.content) == {"session": "abc12345"}
                state["appeal_posted"] = True
                return httpx.Response(200, request=request, json={"code": 0})
            # The status endpoint can still lag behind the accepted appeal;
            # Zhihu's own page treats POST code == 0 as unblocked as well.
            return httpx.Response(
                200,
                request=request,
                json={
                    "block_level": 1,
                    "redirect_url": "/account/unhuman?type=S6E3V1&session=abc12345",
                },
            )
        if request.url.host == "captcha.zhihu.com" and path == "/api/v1/captcha":
            assert request.headers["x-zse-93"] == "101_3_3.0"
            assert request.headers["x-zse-96"].startswith("2.0_")
            if request.method == "POST":
                return httpx.Response(
                    200,
                    request=request,
                    json={
                        "script": [
                            "https://cstaticdun.126.net/load.min.js",
                            "https://captcha.zhihu.com/api/v1/captcha/js"
                            "?appId=lsxNQs26Wva2&captchaId=test-id"
                            "&sessionId=captcha-session",
                        ]
                    },
                )
            assert request.method == "PUT"
            assert json.loads(request.content) == {
                "ticket": "ne-ticket",
                "appId": "lsxNQs26Wva2",
                "sessionId": "captcha-session",
            }
            return httpx.Response(200, request=request, json={"success": True})
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = ZhihuLoginProvider(make_parser_config("zhihu"), client=client)
        with pytest.raises(PlatformVerificationRequired) as exc_info:
            await provider.create_qr_challenge()
        verification = exc_info.value.verification
        assert verification is not None
        payload = verification.public_payload()
        assert payload["available"] is True
        assert payload["kind"] == "zhihu_captcha"
        assert len(payload["scripts"]) == 2
        assert await verification.submit("ne-ticket") == {"success": True}
        assert len(client.cookies) == 0
        await asyncio.wait_for(verification.wait(), 1)


@pytest.mark.asyncio
async def test_zhihu_qr_login_restarts_session_after_verification(make_parser_config):
    state = {"verified": False}
    seen_cookie_headers: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        cookie_header = request.headers.get("cookie", "")
        if path == "/signin":
            stale = "d_c0=" in cookie_header or "_xsrf=" in cookie_header
            if not state["verified"] or stale:
                return httpx.Response(
                    302,
                    request=request,
                    headers={
                        "Location": "https://www.zhihu.com/account/unhuman"
                        "?type=S6E3V1&session=abc12345"
                    },
                )
            return httpx.Response(200, request=request, text="<html>signin</html>")
        if path == "/udid":
            if state["verified"]:
                assert "dc0-old" not in cookie_header
            return httpx.Response(
                200,
                request=request,
                headers=[
                    ("Set-Cookie", "d_c0=dc0-new|123; Domain=.zhihu.com; Path=/")
                    if state["verified"]
                    else ("Set-Cookie", "d_c0=dc0-old|123; Domain=.zhihu.com; Path=/")
                ],
                text="device-id",
            )
        if path == "/api/v3/oauth/captcha":
            if request.method == "GET":
                return httpx.Response(
                    200,
                    request=request,
                    headers=[
                        (
                            "Set-Cookie",
                            "_xsrf=xsrf-new; Domain=.zhihu.com; Path=/"
                            if state["verified"]
                            else "_xsrf=xsrf-old; Domain=.zhihu.com; Path=/",
                        )
                    ],
                    json={"show_captcha": False},
                )
            raise AssertionError("Unexpected captcha method")
        if path == "/api/v4/anticrawl/new_captcha_appeal":
            if request.method == "POST":
                state["verified"] = True
                return httpx.Response(200, request=request, json={"code": 0})
            return httpx.Response(
                200,
                request=request,
                json={
                    "block_level": 0 if state["verified"] else 1,
                    "redirect_url": "/account/unhuman?type=S6E3V1&session=abc12345",
                },
            )
        if request.url.host == "captcha.zhihu.com" and path == "/api/v1/captcha":
            if request.method == "POST":
                return httpx.Response(
                    200,
                    request=request,
                    json={
                        "script": [
                            "https://cstaticdun.126.net/load.min.js",
                            "https://captcha.zhihu.com/api/v1/captcha/js"
                            "?appId=lsxNQs26Wva2&captchaId=test-id"
                            "&sessionId=captcha-session",
                        ]
                    },
                )
            return httpx.Response(200, request=request, json={"success": True})
        if path == "/api/v3/account/api/login/qrcode":
            assert request.method == "POST"
            seen_cookie_headers.append(cookie_header)
            assert "dc0-old" not in cookie_header
            assert "xsrf-old" not in cookie_header
            assert "d_c0=dc0-new" in cookie_header
            return httpx.Response(
                200,
                request=request,
                json={
                    "token": "fresh-token",
                    "link": "https://www.zhihu.com/account/scan/login",
                    "expiresAt": 180,
                },
            )
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        class TestProvider(ZhihuLoginProvider):
            def __init__(self, config):
                super().__init__(config, client=client)

        flow = QRLogin(make_parser_config("zhihu"), TestProvider)
        events = flow.run()
        first = await asyncio.wait_for(anext(events), 2)
        assert first.status is LoginStatus.VERIFICATION_REQUIRED
        assert first.verification is not None
        pending = asyncio.create_task(anext(events))
        await asyncio.sleep(0.05)
        assert await first.verification.submit("ne-ticket") == {"success": True}
        second = await asyncio.wait_for(pending, 2)
        assert second.status is LoginStatus.QR_READY
        assert second.qr_code
        await events.aclose()
    assert len(seen_cookie_headers) == 1


@pytest.mark.asyncio
async def test_zhihu_verification_keeps_captcha_closed_when_appeal_blocked(
    make_parser_config,
):
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/signin":
            return httpx.Response(
                302,
                request=request,
                headers={
                    "Location": "https://www.zhihu.com/account/unhuman"
                    "?type=S6E3V1&session=abc12345"
                },
            )
        if path == "/udid":
            return httpx.Response(
                200,
                request=request,
                headers=[
                    ("Set-Cookie", "d_c0=dc0-value|123; Domain=.zhihu.com; Path=/")
                ],
                text="device-id",
            )
        if path == "/api/v3/oauth/captcha":
            return httpx.Response(
                200,
                request=request,
                headers=[
                    ("Set-Cookie", "_xsrf=xsrf-value; Domain=.zhihu.com; Path=/")
                ],
                json={"show_captcha": False},
            )
        if path == "/api/v4/anticrawl/new_captcha_appeal":
            if request.method == "POST":
                return httpx.Response(
                    200,
                    request=request,
                    json={
                        "error": {
                            "code": 287,
                            "message": "验证失败，请稍后重试",
                            "name": "OwlCustomException",
                        }
                    },
                )
            return httpx.Response(
                200,
                request=request,
                json={
                    "block_level": 1,
                    "redirect_url": "/account/unhuman?type=S6E3V1&session=abc12345",
                },
            )
        if request.url.host == "captcha.zhihu.com" and path == "/api/v1/captcha":
            if request.method == "POST":
                return httpx.Response(
                    200,
                    request=request,
                    json={
                        "script": [
                            "https://cstaticdun.126.net/load.min.js",
                            "https://captcha.zhihu.com/api/v1/captcha/js"
                            "?appId=lsxNQs26Wva2&captchaId=test-id"
                            "&sessionId=captcha-session",
                        ]
                    },
                )
            return httpx.Response(200, request=request, json={"success": True})
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = ZhihuLoginProvider(make_parser_config("zhihu"), client=client)
        with pytest.raises(PlatformVerificationRequired) as exc_info:
            await provider.create_qr_challenge()
        verification = exc_info.value.verification
        assert verification is not None
        outcome = await verification.submit("ne-ticket")
    assert outcome == {
        "success": False,
        "message": "验证失败，请稍后重试",
        "captcha_accepted": True,
    }
    assert verification._hard_block_message(
        {"redirect_url": "/account/unhuman?type=S6E3V1"}
    ) == ""


@pytest.mark.asyncio
async def test_zhihu_verification_reports_only_real_hard_block_message(
    make_parser_config,
):
    state = {"appeal_posted": False}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/signin":
            return httpx.Response(
                302,
                request=request,
                headers={
                    "Location": "https://www.zhihu.com/account/unhuman"
                    "?type=S6E3V1&session=abc12345"
                },
            )
        if path == "/udid":
            return httpx.Response(
                200,
                request=request,
                headers=[
                    ("Set-Cookie", "d_c0=dc0-value|123; Domain=.zhihu.com; Path=/")
                ],
                text="device-id",
            )
        if path == "/api/v3/oauth/captcha":
            return httpx.Response(
                200,
                request=request,
                headers=[
                    ("Set-Cookie", "_xsrf=xsrf-value; Domain=.zhihu.com; Path=/")
                ],
                json={"show_captcha": False},
            )
        if path == "/api/v4/anticrawl/new_captcha_appeal":
            if request.method == "POST":
                state["appeal_posted"] = True
                return httpx.Response(200, request=request, json={})
            block_type = "V9N5K7" if state["appeal_posted"] else "S6E3V1"
            return httpx.Response(
                200,
                request=request,
                json={
                    "block_level": 1,
                    "redirect_url": f"/account/unhuman?type={block_type}&session=abc12345",
                },
            )
        if request.url.host == "captcha.zhihu.com" and path == "/api/v1/captcha":
            if request.method == "POST":
                return httpx.Response(
                    200,
                    request=request,
                    json={
                        "script": [
                            "https://cstaticdun.126.net/load.min.js",
                            "https://captcha.zhihu.com/api/v1/captcha/js"
                            "?appId=lsxNQs26Wva2&captchaId=test-id"
                            "&sessionId=captcha-session",
                        ]
                    },
                )
            return httpx.Response(200, request=request, json={"success": True})
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = ZhihuLoginProvider(make_parser_config("zhihu"), client=client)
        with pytest.raises(PlatformVerificationRequired) as exc_info:
            await provider.create_qr_challenge()
        verification = exc_info.value.verification
        assert verification is not None
        outcome = await verification.submit("ne-ticket")
    assert outcome["success"] is False
    assert outcome["captcha_accepted"] is True
    assert "网络环境异常" in outcome["message"]


@pytest.mark.asyncio
async def test_zhihu_verification_reports_ip_block(make_parser_config):
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/signin":
            return httpx.Response(
                302,
                request=request,
                headers={
                    "Location": "https://www.zhihu.com/account/unhuman"
                    "?type=S6E3V1&session=abc12345"
                },
            )
        if path == "/udid":
            return httpx.Response(
                200,
                request=request,
                headers=[
                    ("Set-Cookie", "d_c0=dc0-value|123; Domain=.zhihu.com; Path=/")
                ],
                text="device-id",
            )
        if path == "/api/v3/oauth/captcha":
            return httpx.Response(
                200,
                request=request,
                headers=[
                    ("Set-Cookie", "_xsrf=xsrf-value; Domain=.zhihu.com; Path=/")
                ],
                json={"show_captcha": False},
            )
        if path == "/api/v4/anticrawl/new_captcha_appeal":
            return httpx.Response(
                200,
                request=request,
                json={
                    "block_level": 1,
                    "redirect_url": "/account/unhuman?type=abuseip",
                },
            )
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = ZhihuLoginProvider(make_parser_config("zhihu"), client=client)
        with pytest.raises(PlatformVerificationRequired) as exc_info:
            await provider.create_qr_challenge()
        payload = exc_info.value.verification.public_payload()
    assert payload["available"] is False
    assert "abuseip" in payload["error"]
