from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from data.plugins.astrbot_plugin_parser.core.config import PluginConfig
from data.plugins.astrbot_plugin_parser.core.models import (
    Platform,
    Post,
    TextContent,
)
from data.plugins.astrbot_plugin_parser.core.sender import MessageSender
from data.plugins.astrbot_plugin_parser.main import PRIVATE_CONFIRM_TTL, ParserPlugin


class FakeEvent:
    def __init__(self, text: str, *, session: str = "session", sender: str = "user"):
        self.message_str = text
        self.unified_msg_origin = session
        self._sender = sender
        self.sent: list[str] = []
        self.stopped = False

    def get_sender_id(self):
        return self._sender

    def plain_result(self, text: str):
        return text

    async def send(self, result):
        self.sent.append(result)

    def stop_event(self):
        self.stopped = True


@pytest.fixture
def plugin():
    instance = ParserPlugin.__new__(ParserPlugin)
    instance.cfg = Mock(
        spec=PluginConfig,
        rules=SimpleNamespace(
            whitelist=[],
            blacklist=[],
            require_at_in_group=False,
            enable_reply_parse=True,
        ),
    )
    instance.sender = Mock(spec=MessageSender, send_post=AsyncMock(return_value=True))
    instance.service = SimpleNamespace(remember_sent_post=Mock())
    instance._pending_confirmations = {}
    return instance


def make_post(*, private: bool, visibility: str = "") -> Post:
    return Post(
        Platform("cnb", "CNB"),
        url="https://cnb.cool/SOMCP/TEST/-/issues/1",
        title="私密标题",
        contents=[TextContent("私密正文")],
        is_private=private,
        repo_visibility=visibility,
    )


@pytest.mark.asyncio
async def test_public_post_is_sent_without_confirmation(plugin):
    event = FakeEvent("https://cnb.cool/cnb/feedback/-/issues/1")
    post = make_post(private=False)

    assert await plugin._send_post_with_confirmation(event, post) is True

    plugin.sender.send_post.assert_awaited_once_with(event, post)
    assert event.sent == []
    assert plugin._pending_confirmations == {}


@pytest.mark.asyncio
async def test_private_post_waits_for_confirmation_before_sending(plugin):
    event = FakeEvent("https://cnb.cool/SOMCP/TEST/-/issues/1")
    post = make_post(private=True)

    assert await plugin._send_post_with_confirmation(event, post) is False

    plugin.sender.send_post.assert_not_awaited()
    assert len(event.sent) == 1
    assert event.sent[0].startswith("检测到 CNB 私有仓库链接")
    assert "私有仓库" in event.sent[0]
    assert "确认" in event.sent[0]
    assert "私密标题" not in event.sent[0]
    assert "私密正文" not in event.sent[0]
    assert ("session", "user") in plugin._pending_confirmations

    reply = FakeEvent("确认")
    assert await plugin._handle_pending_confirmation(reply, reply.message_str) is True

    plugin.sender.send_post.assert_awaited_once_with(reply, post)
    assert reply.stopped is True
    assert ("session", "user") not in plugin._pending_confirmations


@pytest.mark.asyncio
async def test_secret_repository_is_forbidden_without_confirmation(plugin):
    event = FakeEvent("https://cnb.cool/SOMCP/TEST2/-/issues/1")
    post = make_post(private=True, visibility="secret")

    assert await plugin._send_post_with_confirmation(event, post) is False

    plugin.sender.send_post.assert_not_awaited()
    assert event.sent == ["密钥仓库不允许解析"]
    assert plugin._pending_confirmations == {}


@pytest.mark.asyncio
async def test_cancel_private_post_discards_pending_confirmation(plugin):
    event = FakeEvent("https://cnb.cool/SOMCP/TEST/-/issues/1")
    post = make_post(private=True)
    await plugin._send_post_with_confirmation(event, post)

    reply = FakeEvent("取消")
    assert await plugin._handle_pending_confirmation(reply, reply.message_str) is True

    plugin.sender.send_post.assert_not_awaited()
    assert reply.stopped is True
    assert "已取消解析私有仓库链接" in reply.sent[0]
    assert plugin._pending_confirmations == {}


@pytest.mark.asyncio
async def test_confirmation_is_scoped_to_sender_session_and_ttl(plugin):
    event = FakeEvent("https://cnb.cool/SOMCP/TEST/-/issues/1")
    post = make_post(private=True)
    await plugin._send_post_with_confirmation(event, post)

    other_sender = FakeEvent("确认", sender="other")
    assert (
        await plugin._handle_pending_confirmation(
            other_sender, other_sender.message_str
        )
        is False
    )
    plugin.sender.send_post.assert_not_awaited()
    assert ("session", "user") in plugin._pending_confirmations

    key = ("session", "user")
    plugin._pending_confirmations[key] = (post, 0.0)
    before = PRIVATE_CONFIRM_TTL
    assert before > 0
    expired_reply = FakeEvent("确认")
    assert (
        await plugin._handle_pending_confirmation(
            expired_reply, expired_reply.message_str
        )
        is False
    )
    plugin.sender.send_post.assert_not_awaited()
    assert plugin._pending_confirmations == {}
