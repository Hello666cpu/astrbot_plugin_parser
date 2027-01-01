"""Exercise Douyin QR login."""

import base64
import hashlib
import hmac
from urllib.parse import parse_qsl

import httpx
import pytest

from data.plugins.astrbot_plugin_parser.core.login.base import (
    LoginPollState,
    PlatformLoginError,
    PlatformVerificationRequired,
)
from data.plugins.astrbot_plugin_parser.core.parsers.douyin import DouyinParser
from data.plugins.astrbot_plugin_parser.core.parsers.douyin.login import (
    DouyinLoginProvider,
)

PNG_BYTES = b"\x89PNG\r\n\x1a\nfake-qr"
QR_PATH = "/passport/web/get_qrcode/"
POLL_PATH = "/passport/web/check_qrconnect/"


def _expected_passport_sign(
    params: dict[str, str],
    body_fields: dict[str, str],
) -> tuple[str, str]:
    signed_params = {
        key: value
        for key, value in params.items()
        if key not in {"sign", "qs", "msToken", "a_bogus"}
    }
    sign_keys = sorted(signed_params)[:10]
    query_string = "&".join(
        f"{key}={signed_params[key]}" for key in sign_keys
    )
    body_string = "&".join(
        f"{key}={body_fields[key]}" for key in sorted(body_fields)
    )
    source = (
        f"{query_string}&{body_string}"
        f"&app_key={DouyinLoginProvider.WEB_APP_KEY}"
    )
    sign = hashlib.sha256(source.encode("utf-8")).hexdigest()
    qs = "".join(f"{byte ^ 5:02x}" for byte in ",".join(sign_keys).encode())
    return sign, qs


def _assert_passport_headers(
    request: httpx.Request,
    params: dict[str, str],
) -> None:
    assert params["ts"]
    assert params["p_ts"]
    assert params["p_no"]
    assert params["msToken"]
    assert len(params["msToken"]) == 156
    assert params["a_bogus"]
    assert params["fp"] == params["verifyFp"]
    assert params["fp"].startswith("verify_")
    assert request.headers["User-Agent"] == DouyinLoginProvider.USER_AGENT
    assert request.headers["Origin"] == "https://www.douyin.com"
    assert request.headers["web-sdk-version"] == "1"
    assert request.headers["x-tt-passport-trace-id"] == params["biz_trace_id"]
    assert request.headers["x-tt-passport-verify-portrait"].endswith(".login")

    timestamp = params["ts"]
    prk = hmac.new(
        timestamp.encode(),
        DouyinLoginProvider.WEB_APP_KEY.encode(),
        hashlib.sha256,
    ).digest()
    okm = hmac.new(prk, b"\x01", hashlib.sha256).digest()[:32]
    path = request.url.path
    content = f"aid=6383&path={path}&ts={timestamp}"
    expected = hmac.new(okm, content.encode(), hashlib.sha256).hexdigest()
    assert request.headers["x-tt-passport-aid-sign"] == expected


def test_parser_exposes_qr_login(make_parser):
    parser = make_parser(DouyinParser)
    assert parser.login_flow is not None


@pytest.mark.asyncio
async def test_douyin_qr_login_creates_challenge_from_base64_image(
    make_parser_config,
):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.host == "www.douyin.com"
        assert request.url.path == QR_PATH
        params = dict(request.url.params)
        assert params["need_logo"] == "false"
        assert params["is_new_login"] == "1"
        assert params["need_short_url"] == "true"
        assert params["next"] == "https://www.douyin.com"
        assert params["device_platform"] == "web_app"
        _assert_passport_headers(request, params)
        sign, qs = _expected_passport_sign(params, {})
        assert params["sign"] == sign
        assert params["qs"] == qs
        assert "ttwid=configured-device" in request.headers["Cookie"]
        assert "sessionid" not in request.headers["Cookie"]
        return httpx.Response(
            200,
            request=request,
            json={
                "data": {
                    "qrcode": base64.b64encode(PNG_BYTES).decode(),
                    "token": "one-time-token",
                    "is_frontier": True,
                }
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = DouyinLoginProvider(
            make_parser_config(
                "douyin", cookies="ttwid=configured-device; sessionid=must-not-reuse"
            ),
            client=client,
        )
        challenge = await provider.create_qr_challenge()

    assert challenge.session_key == "one-time-token"
    assert challenge.image_bytes == PNG_BYTES
    assert challenge.expires_in_seconds == 180


@pytest.mark.asyncio
async def test_douyin_qr_login_polls_signed_request_and_collects_cookies(
    make_parser_config,
):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.host == "www.douyin.com"
        assert request.url.path == POLL_PATH
        assert request.headers["Content-Type"].startswith(
            "application/x-www-form-urlencoded"
        )
        params = dict(request.url.params)
        assert "is_new_login" not in params
        assert "need_logo" not in params
        body = request.content.decode("utf-8")
        body_fields = dict(parse_qsl(body, keep_blank_values=True))
        assert body_fields == {
            "need_logo": "false",
            "is_frontier": "true",
            "token": "one-time-token",
            "is_new_login": "1",
            "next": "https://www.douyin.com",
            "need_short_url": "true",
        }
        _assert_passport_headers(request, params)
        sign, qs = _expected_passport_sign(params, body_fields)
        assert params["sign"] == sign
        assert params["qs"] == qs
        return httpx.Response(
            200,
            request=request,
            headers=[
                ("Content-Type", "application/json"),
                (
                    "Set-Cookie",
                    "sessionid=session-secret; Domain=.douyin.com; Path=/",
                ),
                (
                    "Set-Cookie",
                    "ttwid=device-session; Domain=.douyin.com; Path=/",
                ),
                (
                    "Set-Cookie",
                    "not_needed=ignore-me; Domain=.douyin.com; Path=/",
                ),
            ],
            content=(
                b'{"data":{"status":"confirmed","error_code":0},'
                b'"message":"success"}'
            ),
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        client.cookies.set("foreign", "must-not-save", domain="example.com")
        provider = DouyinLoginProvider(make_parser_config("douyin"), client=client)
        result = await provider.poll_qr_status("one-time-token")

    assert result.state == LoginPollState.SUCCESS
    assert "sessionid=session-secret" in result.cookie_header
    assert "ttwid=device-session" in result.cookie_header
    assert "not_needed" not in result.cookie_header
    assert "foreign" not in result.cookie_header


@pytest.mark.asyncio
async def test_douyin_qr_login_rejects_untrusted_qr_url_without_leaking_token(
    make_parser_config,
):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            request=request,
            json={
                "data": {
                    "qrcode": "https://example.com/steal-login.jpg",
                    "token": "secret-one-time-token",
                }
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = DouyinLoginProvider(
            make_parser_config("douyin", cookies="ttwid=configured-device"),
            client=client,
        )
        with pytest.raises(
            PlatformLoginError, match="无效的登录二维码图片"
        ) as exc_info:
            await provider.create_qr_challenge()

    assert "secret-one-time-token" not in str(exc_info.value)
    assert "example.com" not in str(exc_info.value)


@pytest.mark.asyncio
async def test_douyin_qr_login_rejects_untrusted_confirm_redirect(
    make_parser_config,
):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            request=request,
            json={
                "data": {
                    "status": "confirmed",
                    "redirect_url": "https://example.com/steal-ticket",
                }
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = DouyinLoginProvider(make_parser_config("douyin"), client=client)
        with pytest.raises(PlatformLoginError, match="无效的登录确认信息"):
            await provider.poll_qr_status("one-time-token")


@pytest.mark.asyncio
async def test_douyin_qr_login_reports_security_verification(
    make_parser_config,
):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            request=request,
            json={
                "data": {"error_code": 4031, "captcha": ""},
                "message": "网站存在安全风险",
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = DouyinLoginProvider(
            make_parser_config("douyin", cookies="ttwid=configured-device"),
            client=client,
        )
        with pytest.raises(PlatformVerificationRequired):
            await provider.create_qr_challenge()
