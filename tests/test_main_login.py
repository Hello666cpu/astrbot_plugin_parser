"""Test chat login verification handoff to Web login."""

import asyncio
from contextlib import aclosing

import pytest
from data.plugins.astrbot_plugin_parser import main as parser_main
from data.plugins.astrbot_plugin_parser.core.models import (
    LoginEvent,
    LoginStatus,
    Platform,
)
from data.plugins.astrbot_plugin_parser.core.service import ParserService


class FakeEvent:
    def plain_result(self, message):
        return message

    def chain_result(self, chain):
        return chain


@pytest.mark.asyncio
async def test_chat_verification_releases_login_lock_for_web_relogin(
    make_parser_config,
):
    config = make_parser_config("douyin")
    service = ParserService(config)
    flows = 0

    class FakeVerification:
        id = "chat-verification"
        available = True
        error = ""

        def __init__(self):
            self.cancelled = False

        async def prepare(self):
            return None

        async def wait(self):
            await asyncio.Event().wait()

        def public_payload(self):
            return {"id": self.id, "available": self.available}

        def cancel(self):
            self.cancelled = True

    verification = FakeVerification()

    async def login_flow():
        nonlocal flows
        flows += 1
        if flows == 1:
            yield LoginEvent(LoginStatus.SCANNED)
            yield LoginEvent(
                LoginStatus.VERIFICATION_REQUIRED,
                verification=verification,
            )
            await verification.wait()
        else:
            yield LoginEvent(LoginStatus.QR_READY, qr_code=b"png")
            yield LoginEvent(LoginStatus.SUCCESS)

    service._login_flows["douyin"] = (
        Platform("douyin", "抖音"),
        login_flow,
    )
    plugin = parser_main.ParserPlugin.__new__(parser_main.ParserPlugin)
    plugin.service = service
    event = FakeEvent()

    async def run_chat_logins():
        return [result async for result in plugin.login(event, "douyin")]

    async with asyncio.timeout(2):
        results = await run_chat_logins()

    assert results == [
        "二维码已扫描，请确认登录",
        "请在插件弹窗中重新发起登录并完成平台安全验证",
    ]
    assert verification.cancelled is True
    assert service._active_logins == {}
    async with aclosing(service.login("douyin")) as web_updates:
        first = await anext(web_updates)
        assert first.status is LoginStatus.QR_READY
    assert flows == 2


@pytest.mark.asyncio
async def test_chat_login_reports_refused_status(make_parser_config):
    config = make_parser_config("douyin")
    service = ParserService(config)

    async def login_flow():
        yield LoginEvent(LoginStatus.REFUSED)
        return

    service._login_flows["douyin"] = (
        Platform("douyin", "抖音"),
        login_flow,
    )
    plugin = parser_main.ParserPlugin.__new__(parser_main.ParserPlugin)
    plugin.service = service
    event = FakeEvent()

    results = [result async for result in plugin.login(event, "douyin")]

    assert results == ["已拒绝扫码登录，请重新生成"]
