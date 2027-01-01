"""Exercise the shared QR login flow."""

import asyncio
from contextlib import aclosing
from io import BytesIO
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from data.plugins.astrbot_plugin_parser.core.login import qr as qr_module
from data.plugins.astrbot_plugin_parser.core.login.base import (
    LoginPollResult,
    LoginPollState,
    PlatformBrowserCookieRequired,
    PlatformLoginError,
    PlatformTransientLoginError,
    PlatformVerificationRequired,
    QRLoginChallenge,
    QRLoginProvider,
)
from data.plugins.astrbot_plugin_parser.core.login.qr import QRLogin
from data.plugins.astrbot_plugin_parser.core.models import LoginStatus, Platform
from data.plugins.astrbot_plugin_parser.core.service import ParserService


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "outcome", ["success", "verification", "browser-cookie", "cancel"]
)
async def test_qr_login_converts_images_and_closes_provider(
    make_parser_config, outcome
):
    close = AsyncMock()
    image = BytesIO()
    Image.new("RGB", (8, 8)).save(image, format="JPEG")

    class TestProvider(QRLoginProvider):
        name = "zhihu"
        display_name = "Zhihu"

        async def create_qr_challenge(self):
            return QRLoginChallenge("challenge", image.getvalue(), 60)

        async def poll_qr_status(self, session_key):
            assert session_key == "challenge"
            if outcome == "verification":
                raise PlatformVerificationRequired("verification")
            if outcome == "browser-cookie":
                raise PlatformBrowserCookieRequired("browser cookie required")
            return LoginPollResult(LoginPollState.SUCCESS, "z_c0=new")

        async def get_current_user(self, cookie_header):
            raise AssertionError("Unexpected account lookup")

        async def aclose(self):
            await close()
            await super().aclose()

    config = make_parser_config("zhihu", cookies="z_c0=previous")
    parser_service = ParserService(config)
    flow = QRLogin(config, TestProvider)
    parser_service._login_flows["zhihu"] = (Platform("zhihu", "Zhihu"), flow.run)
    async with aclosing(parser_service.login("zhihu")) as events:
        qr = await anext(events)
        assert qr.status is LoginStatus.QR_READY
        qr_code = qr.qr_code
        assert qr_code is not None
        assert qr_code.startswith(b"\x89PNG\r\n\x1a\n")
        if outcome != "cancel":
            result = await anext(events)
            expected = {
                "success": LoginStatus.SUCCESS,
                "verification": LoginStatus.VERIFICATION_REQUIRED,
                "browser-cookie": LoginStatus.BROWSER_COOKIE_REQUIRED,
            }[outcome]
            assert result.status is expected
    close.assert_awaited_once()
    assert config.get_cookies("zhihu") == (
        "z_c0=new" if outcome == "success" else "z_c0=previous"
    )


@pytest.mark.asyncio
async def test_qr_login_surfaces_platform_error_message(make_parser_config):
    image = BytesIO()
    Image.new("RGB", (8, 8)).save(image, format="JPEG")

    class TestProvider(QRLoginProvider):
        name = "zhihu"
        display_name = "Zhihu"

        async def create_qr_challenge(self):
            return QRLoginChallenge("challenge", image.getvalue(), 60)

        async def poll_qr_status(self, session_key):
            raise PlatformLoginError("CNB 账号已被封禁，无法登录。")

        async def get_current_user(self, cookie_header):
            raise AssertionError("Unexpected account lookup")

    config = make_parser_config("zhihu", cookies="z_c0=previous")
    flow = QRLogin(config, TestProvider)
    async with aclosing(flow.run()) as events:
        qr = await anext(events)
        assert qr.status is LoginStatus.QR_READY
        failed = await anext(events)
    assert failed.status is LoginStatus.FAILED
    assert failed.message == "CNB 账号已被封禁，无法登录。"


@pytest.mark.asyncio
async def test_qr_login_retries_transient_poll_errors(make_parser_config, monkeypatch):
    image = BytesIO()
    Image.new("RGB", (8, 8)).save(image, format="JPEG")
    sleeps: list[float] = []
    real_sleep = asyncio.sleep

    async def fake_sleep(delay):
        sleeps.append(delay)
        await real_sleep(0)

    monkeypatch.setattr(qr_module.asyncio, "sleep", fake_sleep)
    calls = {"poll": 0}

    class TestProvider(QRLoginProvider):
        name = "zhihu"
        display_name = "Zhihu"

        async def create_qr_challenge(self):
            return QRLoginChallenge("challenge", image.getvalue(), 60)

        async def poll_qr_status(self, session_key):
            calls["poll"] += 1
            if calls["poll"] == 1:
                raise PlatformTransientLoginError("temporary failure")
            return LoginPollResult(LoginPollState.SUCCESS, "z_c0=new")

        async def get_current_user(self, cookie_header):
            raise AssertionError("Unexpected account lookup")

    config = make_parser_config("zhihu", cookies="z_c0=previous")
    flow = QRLogin(config, TestProvider)
    async with aclosing(flow.run()) as events:
        qr = await anext(events)
        assert qr.status is LoginStatus.QR_READY
        credential = await anext(events)
    assert credential.cookies == "z_c0=new"
    assert calls["poll"] == 2
    assert sleeps == [QRLogin.RETRY_INITIAL_DELAY]


@pytest.mark.asyncio
async def test_qr_login_check_preserves_inconclusive_result(make_parser_config):
    class TestProvider(QRLoginProvider):
        name = "zhihu"
        display_name = "Zhihu"

        async def create_qr_challenge(self):
            raise AssertionError("Unexpected QR challenge")

        async def poll_qr_status(self, session_key):
            raise AssertionError("Unexpected QR poll")

        async def get_current_user(self, cookie_header):
            return None

    config = make_parser_config("zhihu", cookies="z_c0=configured")
    flow = QRLogin(config, TestProvider)

    assert await flow.check("z_c0=configured") is None


@pytest.mark.asyncio
async def test_qr_login_waits_for_in_plugin_verification(make_parser_config):
    image = BytesIO()
    Image.new("RGB", (8, 8)).save(image, format="PNG")

    class FakeVerification:
        id = "verification-id"
        available = True
        error = ""

        def __init__(self):
            self.ready = asyncio.Event()

        async def prepare(self):
            return None

        async def wait(self):
            await self.ready.wait()

        async def submit(self, result):
            assert result == "ne-ticket"
            self.ready.set()
            return {"success": True}

        def public_payload(self):
            return {"id": self.id, "available": self.available}

        def cancel(self):
            return None

    class TestProvider(QRLoginProvider):
        name = "zhihu"
        display_name = "Zhihu"
        calls = 0

        async def create_qr_challenge(self):
            TestProvider.calls += 1
            if TestProvider.calls == 1:
                raise PlatformVerificationRequired(
                    "verification", verification=FakeVerification()
                )
            return QRLoginChallenge("challenge", image.getvalue(), 60)

        async def poll_qr_status(self, session_key):
            return LoginPollResult(LoginPollState.SUCCESS, "z_c0=new")

        async def get_current_user(self, cookie_header):
            raise AssertionError("Unexpected account lookup")

    config = make_parser_config("zhihu", cookies="z_c0=previous")
    flow = QRLogin(config, TestProvider)
    async with aclosing(flow.run()) as events:
        verification_event = await anext(events)
        assert verification_event.status is LoginStatus.VERIFICATION_REQUIRED
        verification = verification_event.verification
        assert verification.public_payload()["id"] == "verification-id"
        pending = asyncio.create_task(anext(events))
        await asyncio.sleep(0)
        assert await verification.submit("ne-ticket") == {"success": True}
        qr_event = await asyncio.wait_for(pending, 1)
        assert qr_event.status is LoginStatus.QR_READY
        credential = await anext(events)
        assert credential.cookies == "z_c0=new"
