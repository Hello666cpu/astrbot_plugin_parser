"""Tests for quoted follow-up handling and sent-message tracking."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from astrbot.core.message.components import Plain, Reply
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from data.plugins.astrbot_plugin_parser.core import sender as sender_module
from data.plugins.astrbot_plugin_parser.core.models import (
    Platform,
    Post,
    TextContent,
)
from data.plugins.astrbot_plugin_parser.core.renderer import PostCardRenderer
from data.plugins.astrbot_plugin_parser.core.sender import MessageSender
from data.plugins.astrbot_plugin_parser.core.service import ParserService
from data.plugins.astrbot_plugin_parser.core.utils.references import PostReferenceStore
from data.plugins.astrbot_plugin_parser.main import ParserPlugin

PLATFORM = Platform("x", "X")


def _post(title: str, body: str, url: str) -> Post:
    return Post(
        PLATFORM,
        url=url,
        title=title,
        contents=[TextContent(body)],
    )


def _plugin(make_parser_config, *, enabled: bool = True):
    cfg = make_parser_config("bilibili")
    cfg.understand.enable = enabled
    cfg.rules = SimpleNamespace(
        whitelist=[],
        blacklist=[],
        require_at_in_group=False,
        enable_reply_parse=True,
    )
    plugin = ParserPlugin.__new__(ParserPlugin)
    plugin.cfg = cfg
    plugin.service = Mock(spec=ParserService, parse_message=AsyncMock())
    plugin.sender = Mock(spec=MessageSender, send_post=AsyncMock())
    plugin.references = PostReferenceStore()
    plugin.understand = SimpleNamespace(
        enabled=enabled, answer=AsyncMock(return_value="回答")
    )
    return plugin


def _event(reply_id: str, text: str = "总结"):
    chain = [Reply(id=reply_id, chain=[], sender_id="bot", message_str=""), Plain(text)]
    event = Mock(spec=AstrMessageEvent)
    event.unified_msg_origin = "session"
    event.message_str = text
    event.get_messages = Mock(return_value=chain)
    event.get_self_id = Mock(return_value="bot")
    event.send = AsyncMock()
    event.plain_result = Mock(return_value="answer-result")
    event.stop_event = Mock()
    return event


@pytest.mark.asyncio
async def test_quoted_followup_answers_only_from_referenced_post(
    make_parser_config,
):
    plugin = _plugin(make_parser_config)
    first = _post("第一篇", "第一篇正文", "https://example.com/1")
    second = _post("第二篇", "第二篇正文", "https://example.com/2")
    plugin.references.record("session", first, 101)
    plugin.references.record("session", second, 202)

    event = _event("202", "这篇讲了什么？")
    await plugin.on_message(event)

    plugin.understand.answer.assert_awaited_once_with(second, "这篇讲了什么？")
    event.send.assert_awaited_once_with("answer-result")
    event.stop_event.assert_called_once()
    plugin.service.parse_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_empty_question_defaults_to_summary(make_parser_config):
    plugin = _plugin(make_parser_config)
    post = _post("标题", "正文", "https://example.com/1")
    plugin.references.record("session", post, 101)

    event = _event("101", "   ")
    await plugin.on_message(event)

    plugin.understand.answer.assert_awaited_once_with(post, "请总结这条帖子")
    event.send.assert_awaited_once()


@pytest.mark.asyncio
async def test_disabled_understand_does_not_intercept_or_parse_model(
    make_parser_config,
):
    plugin = _plugin(make_parser_config, enabled=False)
    post = _post("标题", "正文", "https://example.com/1")
    plugin.references.record("session", post, 101)

    event = _event("101", "总结")
    await plugin.on_message(event)

    plugin.understand.answer.assert_not_awaited()
    event.stop_event.assert_not_called()
    plugin.service.parse_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_unknown_quoted_message_is_not_intercepted(make_parser_config):
    plugin = _plugin(make_parser_config)
    event = _event("999", "总结")
    await plugin.on_message(event)

    plugin.understand.answer.assert_not_awaited()
    plugin.service.parse_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_aiocqhttp_send_records_message_id_when_understand_enabled(
    make_parser_config, monkeypatch
):
    class AioEvent:
        def __init__(self):
            self.unified_msg_origin = "session"
            self.message_obj = SimpleNamespace(raw_message={"self_id": 999})
            self.bot = SimpleNamespace(
                api=SimpleNamespace(
                    call_action=AsyncMock(return_value={"message_id": 777})
                )
            )
            self.send = AsyncMock()
            self._has_send_oper = False

        @staticmethod
        async def _parse_onebot_json(message):
            return [{"type": "text", "data": {"text": message[0].text}}]

        def is_private_chat(self):
            return False

        def get_group_id(self):
            return "123"

        def get_sender_id(self):
            return "456"

        @staticmethod
        def chain_result(segments):
            return segments

    monkeypatch.setattr(sender_module, "AiocqhttpMessageEvent", AioEvent)
    config = make_parser_config("bilibili")
    config.understand.enable = True
    references = PostReferenceStore()
    service = ParserService(config)
    sender = MessageSender(
        config,
        service,
        PostCardRenderer(config, service),
        references=references,
    )
    post = _post("标题", "正文", "https://example.com/1")
    event = AioEvent()

    error = await sender._send_chain(event, [Plain("hello")], post)

    assert error is None
    event.send.assert_not_awaited()
    assert event._has_send_oper is True
    action = event.bot.api.call_action.await_args.args[0]
    payload = event.bot.api.call_action.await_args.kwargs
    assert action == "send_group_msg"
    assert payload == {
        "message": [{"type": "text", "data": {"text": "hello"}}],
        "group_id": "123",
        "self_id": 999,
    }
    reply = SimpleNamespace(id=777, chain=[], message_str="", sender_id=999)
    assert references.lookup("session", reply, self_id="999") is post


@pytest.mark.asyncio
async def test_sender_does_not_change_send_path_when_understand_disabled(
    make_parser_config, monkeypatch
):
    class AioEvent:
        def __init__(self):
            self.unified_msg_origin = "session"
            self.bot = SimpleNamespace(api=SimpleNamespace(call_action=AsyncMock()))
            self.send = AsyncMock()

        @staticmethod
        def chain_result(segments):
            return segments

    monkeypatch.setattr(sender_module, "AiocqhttpMessageEvent", AioEvent)
    config = make_parser_config("bilibili")
    config.understand.enable = False
    references = PostReferenceStore()
    service = ParserService(config)
    sender = MessageSender(
        config,
        service,
        PostCardRenderer(config, service),
        references=references,
    )
    post = _post("标题", "正文", "https://example.com/1")
    event = AioEvent()

    error = await sender._send_chain(event, [Plain("hello")], post)

    assert error is None
    event.send.assert_awaited_once_with([Plain("hello")])
    event.bot.api.call_action.assert_not_awaited()
    assert references.lookup("session", SimpleNamespace(id=1), self_id="bot") is None


@pytest.mark.asyncio
async def test_non_aiocqhttp_send_records_post_for_single_recent_fallback(
    make_parser_config,
):
    config = make_parser_config("bilibili")
    config.understand.enable = True
    references = PostReferenceStore()
    service = ParserService(config)
    sender = MessageSender(
        config,
        service,
        PostCardRenderer(config, service),
        references=references,
    )
    post = _post("标题", "正文", "https://example.com/1")
    event = SimpleNamespace(
        unified_msg_origin="session",
        chain_result=lambda segments: segments,
        send=AsyncMock(),
    )

    error = await sender._send_chain(event, [Plain("hello")], post)

    assert error is None
    event.send.assert_awaited_once()
    reply = SimpleNamespace(id="", chain=[], message_str="", sender_id="bot")
    assert references.lookup("session", reply, self_id="bot") is post
