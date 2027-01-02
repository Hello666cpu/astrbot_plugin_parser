"""Exercise Douyin QR login."""

import asyncio
import base64
import hashlib
import hmac
from datetime import UTC, datetime
from types import SimpleNamespace
from urllib.parse import parse_qsl

import httpx
import pytest
from data.plugins.astrbot_plugin_parser.core.login.base import (
    LoginPollState,
    PlatformLoginError,
    PlatformVerificationRequired,
)
from data.plugins.astrbot_plugin_parser.core.parsers.douyin import DouyinParser
from data.plugins.astrbot_plugin_parser.core.parsers.douyin import (
    login as douyin_login,
)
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


@pytest.mark.asyncio
async def test_douyin_qr_login_completes_face_verification(
    make_parser_config,
):
    poll_count = 0
    verify_count = 0
    seen_paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal poll_count, verify_count
        path = request.url.path
        seen_paths.append(path)
        if path == POLL_PATH:
            poll_count += 1
            if poll_count == 1:
                return httpx.Response(
                    200,
                    request=request,
                    json={
                        "data": {
                            "status": "",
                            "error_code": 2046,
                            "encrypt_uid": "encrypted-user",
                            "biz_params": {
                                "passport_mfa_retry_tag": "retry-tag",
                                "std_verify_flow_id": "flow-id",
                                "std_verify_scene": "account_login",
                                "std_verify_template": "ato_web",
                                "std_verify_token": "verify-token",
                                "std_verify_type": "MFA",
                                "std_verify_way": "",
                            },
                            "verify_ways": [
                                {
                                    "verify_way": "face_verify",
                                    "scene": "mfa",
                                    "cert_app_id": "6383",
                                    "flow": "auth_multi_panel",
                                    "auth_ticket": "initial-ticket",
                                }
                            ],
                        },
                        "message": "error",
                    },
                )
            assert poll_count == 2
            params = dict(request.url.params)
            _assert_passport_headers(request, params)
            body_fields = dict(
                parse_qsl(
                    request.content.decode("utf-8"),
                    keep_blank_values=True,
                )
            )
            assert body_fields == {
                "need_logo": "false",
                "is_frontier": "true",
                "token": "one-time-token",
                "is_new_login": "1",
                "next": "https://www.douyin.com",
                "need_short_url": "true",
                "passport_mfa_retry_tag": "retry-tag",
                "std_verify_flow_id": "flow-id",
                "std_verify_scene": "account_login",
                "std_verify_template": "ato_web",
                "std_verify_token": "verify-token",
                "std_verify_type": "MFA",
                "std_verify_way": "face_verify",
            }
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
                ],
                content=(
                    b'{"data":{"status":"confirmed","error_code":0},'
                    b'"message":"success"}'
                ),
            )
        if path == "/passport/safe/get_auth_ticket/v1/":
            params = dict(request.url.params)
            assert params["passport_jssdk_version"] == "5.1.2"
            assert params["passport_jssdk_type"] == "lite"
            assert params["is_from_ttaccountsdk"] == "1"
            assert params["aid"] == "6383"
            assert params["language"] == "zh"
            assert params["account_app_language"] == "zh-CN"
            assert params["new_authn_sdk_version"] == "1.0.0.444-web"
            body_fields = dict(
                parse_qsl(
                    request.content.decode("utf-8"),
                    keep_blank_values=True,
                )
            )
            assert body_fields["mode"] == "1"
            assert body_fields["verify_scene"] == "secondary_verify"
            assert body_fields["scene"] == "mfa"
            assert body_fields["std_verify_way"] == "face_verify"
            assert body_fields["verify_way"] == "face_verify"
            assert body_fields["cert_app_id"] == "6383"
            assert body_fields["flow"] == "auth_multi_panel"
            assert body_fields["auth_ticket"] == "initial-ticket"
            assert body_fields["encrypt_uid"] == "encrypted-user"
            assert body_fields["verify_ticket"] == ""
            assert (
                request.headers["x-tt-passport-verify-portrait"].endswith(
                    ".login"
                )
            )
            assert request.headers["x-tt-passport-csrf-token"] == "csrf-token"
            return httpx.Response(
                200,
                request=request,
                json={
                    "message": "success",
                    "data": {
                        "auth_ticket": "fresh-ticket",
                        "cert_app_id": "6383",
                        "flow": "auth_multi_panel",
                        "scene": "mfa",
                    },
                },
            )
        if path == "/passport/safe/verify_auth_ticket/":
            verify_count += 1
            body_fields = dict(
                parse_qsl(
                    request.content.decode("utf-8"),
                    keep_blank_values=True,
                )
            )
            assert body_fields["need_auth_action_detail"] == "true"
            assert body_fields["auth_ticket"] == "fresh-ticket"
            assert body_fields["scene"] == "mfa"
            assert body_fields["aid"] == "6383"
            assert body_fields["std_verify_way"] == "face_verify"
            assert body_fields["encrypt_uid"] == "encrypted-user"
            if verify_count == 1:
                return httpx.Response(
                    200,
                    request=request,
                    json={
                        "message": "success",
                        "data": {
                            "check_result": 2,
                            "has_action_query": False,
                            "ticket": "",
                        },
                    },
                )
            return httpx.Response(
                200,
                request=request,
                json={
                    "message": "success",
                    "data": {
                        "check_result": 0,
                        "has_action_query": False,
                        "ticket": "verified-ticket",
                    },
                },
            )
        raise AssertionError(f"unexpected path: {path}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        client.cookies.set(
            "passport_csrf_token",
            "csrf-token",
            domain=".douyin.com",
            path="/",
        )
        provider = DouyinLoginProvider(
            make_parser_config("douyin", cookies="ttwid=configured-device"),
            client=client,
        )
        provider.MFA_POLL_INTERVAL_SECONDS = 0.0
        first = await provider.poll_qr_status("one-time-token")
        waiting = await provider.poll_qr_status("one-time-token")
        completed = await provider.poll_qr_status("one-time-token")

    assert first.state == LoginPollState.WAITING
    assert first.qr_code is not None
    assert first.qr_code.startswith(b"\x89PNG\r\n\x1a\n")
    assert first.message == DouyinLoginProvider.MFA_QR_MESSAGE
    assert first.extend_seconds == DouyinLoginProvider.MFA_QR_EXPIRES_IN_SECONDS
    assert waiting.state == LoginPollState.WAITING
    assert waiting.qr_code is None
    assert completed.state == LoginPollState.SUCCESS
    assert "sessionid=session-secret" in completed.cookie_header
    assert verify_count == 2
    assert seen_paths == [
        POLL_PATH,
        "/passport/safe/get_auth_ticket/v1/",
        "/passport/safe/verify_auth_ticket/",
        "/passport/safe/verify_auth_ticket/",
        POLL_PATH,
    ]
    assert DouyinLoginProvider._mfa_deep_link(
        "mfa",
        "6383",
        "auth_multi_panel",
        "fresh-ticket",
    ) == (
        "aweme://aweme/cert/verify?scene=mfa&cert_app_id=6383"
        "&flow=auth_multi_panel&ticket=fresh-ticket&ignore_result=true"
    )


@pytest.mark.asyncio
async def test_douyin_qr_login_completes_sms_verification(
    make_parser_config,
):
    poll_count = 0
    send_count = 0
    validate_count = 0
    seen_paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal poll_count, send_count, validate_count
        path = request.url.path
        seen_paths.append(path)
        if path == POLL_PATH:
            poll_count += 1
            if poll_count == 1:
                return httpx.Response(
                    200,
                    request=request,
                    json={
                        "data": {
                            "status": "",
                            "error_code": 2046,
                            "encrypt_uid": "encrypted-user",
                            "verify_ticket": "verify-ticket",
                            "biz_params": {
                                "passport_mfa_retry_tag": "retry-tag",
                                "std_verify_flow_id": "flow-id",
                                "std_verify_scene": "account_login",
                                "std_verify_template": "ato_web",
                                "std_verify_token": "verify-token",
                                "std_verify_type": "MFA",
                                "std_verify_way": "",
                            },
                            "verify_ways": [
                                {
                                    "verify_way": "face_verify",
                                    "scene": "mfa",
                                    "cert_app_id": "6383",
                                    "flow": "auth_multi_panel",
                                    "auth_ticket": "initial-ticket",
                                },
                                {
                                    "verify_way": "mobile_sms_verify",
                                    "act_type": "22",
                                    "mobile": "135******10",
                                },
                            ],
                        },
                        "message": "error",
                    },
                )
            assert poll_count == 2
            params = dict(request.url.params)
            _assert_passport_headers(request, params)
            body_fields = dict(
                parse_qsl(
                    request.content.decode("utf-8"),
                    keep_blank_values=True,
                )
            )
            assert body_fields == {
                "need_logo": "false",
                "is_frontier": "true",
                "token": "one-time-token",
                "is_new_login": "1",
                "next": "https://www.douyin.com",
                "need_short_url": "true",
                "passport_mfa_retry_tag": "retry-tag",
                "std_verify_flow_id": "flow-id",
                "std_verify_scene": "account_login",
                "std_verify_template": "ato_web",
                "std_verify_token": "verify-token",
                "std_verify_type": "MFA",
                "std_verify_way": "mobile_sms_verify",
            }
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
                ],
                content=(
                    b'{"data":{"status":"confirmed","error_code":0},'
                    b'"message":"success"}'
                ),
            )
        if path == "/passport/web/send_code/":
            send_count += 1
            params = dict(request.url.params)
            assert params["passport_jssdk_version"] == "5.1.2"
            assert params["passport_jssdk_type"] == "lite"
            assert params["aid"] == "6383"
            assert request.headers["x-tt-passport-verify-portrait"].endswith(
                ".login"
            )
            assert request.headers["x-tt-passport-csrf-token"] == "csrf-token"
            body_fields = dict(
                parse_qsl(
                    request.content.decode("utf-8"),
                    keep_blank_values=True,
                )
            )
            assert body_fields == {
                "mix_mode": "1",
                "type": "3737",
                "encrypt_uid": "encrypted-user",
                "verify_ticket": "verify-ticket",
                "aid": "6383",
                "std_verify_way": "mobile_sms_verify",
                "is6Digits": "true",
            }
            return httpx.Response(
                200,
                request=request,
                json={"message": "success", "data": {}},
            )
        if path == "/passport/web/validate_code/":
            validate_count += 1
            body_fields = dict(
                parse_qsl(
                    request.content.decode("utf-8"),
                    keep_blank_values=True,
                )
            )
            assert body_fields["mix_mode"] == "1"
            assert body_fields["type"] == "3737"
            assert body_fields["encrypt_uid"] == "encrypted-user"
            assert body_fields["verify_ticket"] == "verify-ticket"
            assert body_fields["aid"] == "6383"
            assert body_fields["std_verify_way"] == "mobile_sms_verify"
            if validate_count == 1:
                return httpx.Response(
                    200,
                    request=request,
                    json={
                        "message": "error",
                        "data": {"description": "验证码错误"},
                    },
                )
            assert body_fields["code"] == "343736313033"
            return httpx.Response(
                200,
                request=request,
                json={
                    "message": "success",
                    "data": {"ticket": "sms-ticket"},
                },
            )
        raise AssertionError(f"unexpected path: {path}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        client.cookies.set(
            "passport_csrf_token",
            "csrf-token",
            domain=".douyin.com",
            path="/",
        )
        provider = DouyinLoginProvider(
            make_parser_config("douyin", cookies="ttwid=configured-device"),
            client=client,
        )
        first = await provider.poll_qr_status("one-time-token")
        assert first.state == LoginPollState.WAITING
        assert first.qr_code is None
        verification = first.verification
        assert verification is not None
        assert first.extend_seconds == verification.TIMEOUT_SECONDS
        assert verification.public_payload() == {
            "id": verification.id,
            "kind": "sms_code",
            "provider": "douyin",
            "available": True,
            "mobile": "135******10",
            "length": 6,
            "sent": False,
            "message": "验证码已发送至 135******10，请输入 6 位验证码。",
        }
        await verification.prepare()
        assert verification.public_payload()["sent"] is True
        waiting = asyncio.create_task(verification.wait())
        assert await verification.submit("000000") == {
            "success": False,
            "message": "验证码错误",
        }
        assert await verification.submit("resend") == {
            "sent": True,
            "message": "验证码已重新发送，请查收。",
        }
        assert send_count == 2
        assert await verification.submit("123456") == {"success": True}
        await asyncio.wait_for(waiting, 1)
        completed = await provider.poll_qr_status("one-time-token")

    assert completed.state == LoginPollState.SUCCESS
    assert "sessionid=session-secret" in completed.cookie_header
    assert validate_count == 2
    assert seen_paths == [
        POLL_PATH,
        "/passport/web/send_code/",
        "/passport/web/validate_code/",
        "/passport/web/send_code/",
        "/passport/web/validate_code/",
        POLL_PATH,
    ]


@pytest.mark.asyncio
async def test_douyin_qr_login_reports_sms_send_failure(
    make_parser_config,
):
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == POLL_PATH:
            return httpx.Response(
                200,
                request=request,
                json={
                    "data": {
                        "status": "",
                        "error_code": 2046,
                        "encrypt_uid": "encrypted-user",
                        "verify_ticket": "verify-ticket",
                        "verify_ways": [
                            {
                                "verify_way": "mobile_sms_verify",
                                "act_type": "22",
                                "mobile": "135******10",
                            }
                        ],
                    },
                    "message": "error",
                },
            )
        if path == "/passport/web/send_code/":
            return httpx.Response(
                200,
                request=request,
                json={
                    "message": "error",
                    "data": {"description": "操作过于频繁，请稍后再试"},
                },
            )
        raise AssertionError(f"unexpected path: {path}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = DouyinLoginProvider(
            make_parser_config("douyin", cookies="ttwid=configured-device"),
            client=client,
        )
        first = await provider.poll_qr_status("one-time-token")
        verification = first.verification
        assert verification is not None
        await verification.prepare()
        assert verification.available is False
        assert verification.error == "操作过于频繁，请稍后再试"
        payload = verification.public_payload()
        assert payload["available"] is False
        assert payload["error"] == "操作过于频繁，请稍后再试"
        with pytest.raises(PlatformLoginError, match="操作过于频繁"):
            await verification.wait()


@pytest.mark.asyncio
async def test_douyin_qr_login_rejects_mfa_without_supported_verification(
    make_parser_config,
):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == POLL_PATH
        return httpx.Response(
            200,
            request=request,
            json={
                "data": {
                    "status": "",
                    "error_code": 2046,
                    "verify_ways": [
                        {
                            "verify_way": "pwd_verify",
                        }
                    ],
                },
                "message": "error",
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = DouyinLoginProvider(
            make_parser_config("douyin", cookies="ttwid=configured-device"),
            client=client,
        )
        with pytest.raises(
            PlatformLoginError, match="未提供短信验证码或刷脸验证方式"
        ):
            await provider.poll_qr_status("one-time-token")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("expire_offset", "unit", "expected"),
    [
        (500, 1, 180),
        (-1, 1, 0),
        (None, 1, 180),
        (240, 1000, 180),
        (10**30, 1, 180),
    ],
)
async def test_douyin_qr_login_honours_expire_time(
    make_parser_config, monkeypatch, expire_offset, unit, expected
):
    now = 1_700_000_000
    monkeypatch.setattr(
        douyin_login,
        "time",
        SimpleNamespace(time=lambda: now, monotonic=lambda: 0.0),
    )

    def handler(request: httpx.Request) -> httpx.Response:
        data = {
            "qrcode": base64.b64encode(PNG_BYTES).decode(),
            "token": "one-time-token",
        }
        if expire_offset is not None:
            data["expire_time"] = (now + expire_offset) * unit
        return httpx.Response(200, request=request, json={"data": data})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = DouyinLoginProvider(
            make_parser_config("douyin", cookies="ttwid=configured-device"),
            client=client,
        )
        challenge = await provider.create_qr_challenge()

    assert challenge.expires_in_seconds == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ("refused", LoginPollState.REFUSED),
        ("5", LoginPollState.REFUSED),
        ("expired", LoginPollState.EXPIRED),
        ("4", LoginPollState.EXPIRED),
    ],
)
async def test_douyin_qr_login_maps_poll_terminal_states(
    make_parser_config, status, expected
):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            request=request,
            json={"data": {"status": status}},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = DouyinLoginProvider(
            make_parser_config("douyin", cookies="ttwid=configured-device"),
            client=client,
        )
        result = await provider.poll_qr_status("one-time-token")

    assert result.state == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status_code", "content_type", "body"),
    [
        (
            403,
            "application/json",
            b'{"data":{"error_code":4031,"captcha":""},"message":"risk"}',
        ),
        (
            412,
            "text/html",
            "<html><body>请完成安全验证</body></html>".encode(),
        ),
    ],
)
async def test_douyin_qr_login_maps_non_2xx_verification_response(
    make_parser_config, status_code, content_type, body
):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            status_code,
            request=request,
            headers={"Content-Type": content_type},
            content=body,
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = DouyinLoginProvider(
            make_parser_config("douyin", cookies="ttwid=configured-device"),
            client=client,
        )
        with pytest.raises(PlatformVerificationRequired):
            await provider.create_qr_challenge()


@pytest.mark.asyncio
async def test_douyin_qr_login_maps_other_non_2xx_error(make_parser_config):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            500,
            request=request,
            json={"data": {"error_code": 0}},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = DouyinLoginProvider(
            make_parser_config("douyin", cookies="ttwid=configured-device"),
            client=client,
        )
        with pytest.raises(PlatformLoginError, match="请求失败"):
            await provider.create_qr_challenge()


def test_douyin_noon_timestamp_uses_utc_date(monkeypatch):
    real_datetime = datetime
    calls = []

    class FakeDateTime(real_datetime):
        @classmethod
        def now(cls, tz=None):
            calls.append(tz)
            if tz is None:
                return real_datetime(2026, 1, 2, 0, 30, tzinfo=UTC)
            return real_datetime(2026, 1, 1, 16, 30, tzinfo=UTC)

    monkeypatch.setattr(douyin_login, "datetime", FakeDateTime)
    assert DouyinLoginProvider._noon_timestamp() == str(
        int(real_datetime(2026, 1, 1, 12, tzinfo=UTC).timestamp())
    )
    assert calls == [UTC]


@pytest.mark.asyncio
async def test_douyin_mfa_qr_uses_qr_validation(make_parser_config, monkeypatch):
    async with httpx.AsyncClient() as client:
        provider = DouyinLoginProvider(
            make_parser_config("douyin", cookies="ttwid=configured-device"),
            client=client,
        )
        validated = []
        original = provider._validate_qr_image

        def validate(content, content_type=""):
            validated.append((content, content_type))
            return original(content, content_type)

        monkeypatch.setattr(provider, "_validate_qr_image", validate)
        qr = provider._render_mfa_qr(
            {
                "scene": "mfa",
                "cert_app_id": "6383",
                "flow": "auth_multi_panel",
                "auth_ticket": "ticket",
            }
        )

    assert qr.startswith(b"\x89PNG\r\n\x1a\n")
    assert validated == [(qr, "image/png")]


@pytest.mark.asyncio
async def test_douyin_csrf_token_ignores_untrusted_domains(make_parser_config):
    async with httpx.AsyncClient() as client:
        client.cookies.set(
            "passport_csrf_token",
            "foreign-token",
            domain="example.com",
            path="/",
        )
        provider = DouyinLoginProvider(
            make_parser_config("douyin", cookies="ttwid=configured-device"),
            client=client,
        )
        assert provider._passport_csrf_token() == ""
        client.cookies.set(
            "passport_csrf_token",
            "trusted-token",
            domain=".douyin.com",
            path="/",
        )
        assert provider._passport_csrf_token() == "trusted-token"


@pytest.mark.asyncio
async def test_douyin_sms_verification_cancel_releases_wait(make_parser_config):
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == POLL_PATH:
            return httpx.Response(
                200,
                request=request,
                json={
                    "data": {
                        "status": "",
                        "error_code": 2046,
                        "encrypt_uid": "encrypted-user",
                        "verify_ticket": "verify-ticket",
                        "verify_ways": [
                            {
                                "verify_way": "mobile_sms_verify",
                                "act_type": "22",
                                "mobile": "135******10",
                            }
                        ],
                    },
                    "message": "error",
                },
            )
        if path == "/passport/web/send_code/":
            return httpx.Response(
                200,
                request=request,
                json={"message": "success", "data": {}},
            )
        raise AssertionError(f"unexpected path: {path}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = DouyinLoginProvider(
            make_parser_config("douyin", cookies="ttwid=configured-device"),
            client=client,
        )
        first = await provider.poll_qr_status("one-time-token")
        verification = first.verification
        assert verification is not None
        await verification.prepare()
        waiting = asyncio.create_task(verification.wait())
        await asyncio.sleep(0)
        verification.cancel()
        with pytest.raises(PlatformLoginError, match="已取消"):
            await asyncio.wait_for(waiting, 1)
        assert verification.available is False
        assert verification.public_payload()["available"] is False
        assert (await verification.submit("123456"))["success"] is False
