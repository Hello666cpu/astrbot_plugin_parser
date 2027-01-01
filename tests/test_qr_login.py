"""Exercise the shared QR login flow."""

import asyncio
from contextlib import aclosing
from io import BytesIO
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from data.plugins.astrbot_plugin_parser.core.login.base import (
    LoginPollResult,
    LoginPollState,
    PlatformBrowserCookieRequired,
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


@pytest.mark.asyncio
async def test_qr_login_resumes_same_qr_after_poll_verification(
    make_parser_config,
):
    image = BytesIO()
    Image.new("RGB", (8, 8)).save(image, format="PNG")
    polls = 0
    challenges = 0

    class FakeSmsVerification:
        id = "sms-verification-id"
        available = True
        error = ""

        def __init__(self):
            self.prepared = False
            self.ready = asyncio.Event()

        async def prepare(self):
            self.prepared = True

        async def wait(self):
            await self.ready.wait()

        async def submit(self, result):
            assert result == "123456"
            self.ready.set()
            return {"success": True}

        def public_payload(self):
            return {
                "id": self.id,
                "kind": "sms_code",
                "available": self.available,
            }

        def cancel(self):
            return None

    verification = FakeSmsVerification()

    class TestProvider(QRLoginProvider):
        name = "douyin"
        display_name = "抖音"

        async def create_qr_challenge(self):
            nonlocal challenges
            challenges += 1
            return QRLoginChallenge("challenge", image.getvalue(), 60)

        async def poll_qr_status(self, session_key):
            nonlocal polls
            polls += 1
            if polls == 1:
                return LoginPollResult(
                    LoginPollState.WAITING,
                    verification=verification,
                    extend_seconds=5,
                )
            return LoginPollResult(LoginPollState.SUCCESS, "sessionid=new")

        async def get_current_user(self, cookie_header):
            raise AssertionError("Unexpected account lookup")

    config = make_parser_config("douyin")
    flow = QRLogin(config, TestProvider)
    async with aclosing(flow.run()) as events:
        first = await anext(events)
        assert first.status is LoginStatus.QR_READY
        pending = asyncio.create_task(anext(events))
        verification_event = await asyncio.wait_for(pending, 1)
        assert verification_event.status is LoginStatus.VERIFICATION_REQUIRED
        assert verification_event.verification is verification
        assert verification.prepared is True
        pending = asyncio.create_task(anext(events))
        await asyncio.sleep(0)
        assert await verification.submit("123456") == {"success": True}
        credential = await asyncio.wait_for(pending, 1)
        assert credential.cookies == "sessionid=new"
    assert polls == 2
    assert challenges == 1


@pytest.mark.asyncio
async def test_qr_login_emits_refreshed_qr_and_extends_deadline(
    make_parser_config,
):
    image = BytesIO()
    Image.new("RGB", (8, 8)).save(image, format="PNG")
    refreshed_image = BytesIO()
    Image.new("RGB", (10, 10)).save(refreshed_image, format="PNG")
    polls = 0

    class TestProvider(QRLoginProvider):
        name = "douyin"
        display_name = "抖音"

        async def create_qr_challenge(self):
            return QRLoginChallenge("challenge", image.getvalue(), 1)

        async def poll_qr_status(self, session_key):
            nonlocal polls
            polls += 1
            if polls == 1:
                return LoginPollResult(
                    LoginPollState.WAITING,
                    qr_code=refreshed_image.getvalue(),
                    message="二次验证",
                    extend_seconds=5,
                )
            return LoginPollResult(LoginPollState.SUCCESS, "sessionid=new")

        async def get_current_user(self, cookie_header):
            raise AssertionError("Unexpected account lookup")

    config = make_parser_config("douyin")
    flow = QRLogin(config, TestProvider)
    async with aclosing(flow.run()) as events:
        first = await anext(events)
        assert first.status is LoginStatus.QR_READY
        refreshed = await anext(events)
        assert refreshed.status is LoginStatus.QR_READY
        assert refreshed.qr_code
        assert refreshed.message == "二次验证"
        credential = await anext(events)
        assert credential.cookies == "sessionid=new"
    assert polls == 2
