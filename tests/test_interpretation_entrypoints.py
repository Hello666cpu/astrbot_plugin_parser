"""Behavioral tests for interpretation links and entry points."""

import asyncio
from unittest.mock import ANY, AsyncMock, Mock, call

import pytest

from astrbot.core.message.components import Plain, Reply
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from data.plugins.astrbot_plugin_parser.core.exception import UnsupportedLinkError
from data.plugins.astrbot_plugin_parser.core.interpret import InterpretService
from data.plugins.astrbot_plugin_parser.core.models import Platform, Post
from data.plugins.astrbot_plugin_parser.core.sender import MessageSender
from data.plugins.astrbot_plugin_parser.core.service import ParserService
from data.plugins.astrbot_plugin_parser.main import ParserPlugin

POST_A = "https://example.com/a"
POST_B = "https://example.com/b"
PLATFORM = Platform("bilibili", "Bilibili")
POSTS = {url: Post(PLATFORM, url=url) for url in (POST_A, POST_B)}


def _plugin(make_parser_config):
    config = make_parser_config("bilibili")
    config.rules.whitelist = []
    config.rules.blacklist = []
    config.rules.require_at_in_group = False
    config.rules.enable_reply_parse = True
    config.interpret.enable = True
    plugin = ParserPlugin.__new__(ParserPlugin)
    plugin.cfg = config
    plugin.service = ParserService(config)
    plugin.sender = Mock(spec=MessageSender)
    plugin.service.parse_message = AsyncMock()
    plugin.service.parse_url = AsyncMock(side_effect=POSTS.__getitem__)
    plugin.interpret_service = InterpretService(config, plugin.service.load_media)
    plugin.interpret_service.answer = AsyncMock(return_value="回答")
    return plugin


def _event(text="", *, reply_id="202", quoted="", session="session"):
    event = Mock(spec=AstrMessageEvent)
    event.unified_msg_origin = session
    event.message_str = text
    event.get_message_str.return_value = text
    event.get_messages.return_value = (
        [Reply(id=reply_id, chain=[Plain(quoted)], sender_id="bot"), Plain(text)]
        if reply_id is not None
        else [Plain(text)]
    )
    event.get_self_id.return_value = "bot"
    event.plain_result.side_effect = lambda answer: answer
    return event


@pytest.mark.asyncio
async def test_command_uses_first_explicit_link_in_blacklisted_chat(make_parser_config):
    plugin = _plugin(make_parser_config)
    plugin.cfg.rules.blacklist = ["session"]
    event = _event(quoted=POST_A)
    responses = plugin.interpret_post(event, f"{POST_B} 讲了什么？ {POST_A}")
    assert await anext(responses) == "回答"
    event.stop_event.assert_not_called()
    with pytest.raises(StopAsyncIteration):
        await anext(responses)
    assert [answer async for answer in plugin.interpret_post(event, "")] == ["回答"]
    assert plugin.service.parse_url.await_args_list == [call(POST_B), call(POST_A)]
    assert plugin.interpret_service.answer.await_args_list == [
        call(POSTS[POST_B], f"讲了什么？ {POST_A}", session_id="session", deadline=ANY),
        call(POSTS[POST_A], "", session_id="session", deadline=ANY),
    ]
    event.stop_event.assert_called()


@pytest.mark.asyncio
async def test_quote_uses_first_link_and_leaves_validation_to_parser(
    make_parser_config,
):
    plugin = _plugin(make_parser_config)
    plugin.service.remember_sent_post("session", POSTS[POST_A])
    event = _event(quoted=f"原帖：{POST_B}，另一个链接：{POST_A}")
    assert [answer async for answer in plugin.interpret_post(event, "总结")] == ["回答"]
    plugin.interpret_service.answer.assert_awaited_once_with(
        POSTS[POST_B], "总结", session_id="session", deadline=ANY
    )
    event = _event(quoted="无关的机器人消息")
    answers = [answer async for answer in plugin.interpret_post(event, "")]
    assert "请提供一个支持的原帖链接" in answers[0]

    unsupported = "https://unsupported.example/"
    plugin.service.parse_url.side_effect = UnsupportedLinkError(unsupported)
    event = _event(quoted=f"{unsupported}，{POST_A}")
    answers = [answer async for answer in plugin.interpret_post(event, "")]
    assert "没有匹配到已启用的解析器" in answers[0]
    assert plugin.service.parse_url.await_args_list == [call(POST_B), call(unsupported)]
    assert plugin.interpret_service.answer.await_count == 1


@pytest.mark.asyncio
async def test_plain_reply_does_not_trigger_interpretation(make_parser_config):
    plugin = _plugin(make_parser_config)
    await plugin.on_message(_event("总结", quoted=POST_A))
    plugin.interpret_service.answer.assert_not_awaited()


@pytest.mark.asyncio
async def test_interpretation_defaults_to_last_successful_delivery(make_parser_config):
    plugin = _plugin(make_parser_config)
    event = _event(reply_id=None)
    plugin.sender.send_post.return_value = True
    await plugin.llm_parse_media_url(event, POST_A)
    plugin.sender.send_post.return_value = False
    await plugin.llm_parse_media_url(event, POST_B)

    assert [answer async for answer in plugin.interpret_post(event, "")] == ["回答"]
    assert await plugin.llm_interpret_post(event, question="图里是什么") == "回答"
    other_chat = _event(POST_B, quoted=POST_B, session="other")
    assert "请提供一个支持的原帖链接" in await plugin.llm_interpret_post(other_chat)
    assert plugin.service.parse_url.await_args_list == [call(POST_A), call(POST_B)]
    assert plugin.interpret_service.answer.await_args_list == [
        call(POSTS[POST_A], "", session_id="session"),
        call(POSTS[POST_A], "图里是什么", session_id="session"),
    ]


@pytest.mark.asyncio
async def test_tool_uses_specified_url_in_chat_outside_whitelist(make_parser_config):
    plugin = _plugin(make_parser_config)
    plugin.cfg.rules.whitelist = ["other"]
    plugin.service.remember_sent_post("session", POSTS[POST_A])
    event = _event(POST_A, quoted=POST_A)

    assert (
        await plugin.llm_interpret_post(event, url=f" {POST_B} ", question="讲了什么？")
        == "回答"
    )
    plugin.service.parse_url.assert_awaited_once_with(POST_B)
    plugin.interpret_service.answer.assert_awaited_once_with(
        POSTS[POST_B], "讲了什么？", session_id="session", deadline=ANY
    )
    event.get_message_str.assert_not_called()
    event.get_messages.assert_not_called()


@pytest.mark.asyncio
async def test_parsing_is_bounded_by_the_interpretation_timeout(make_parser_config):
    plugin = _plugin(make_parser_config)
    plugin.cfg.interpret.timeout = 0.01

    async def stalled_parse(url):
        await asyncio.Event().wait()

    plugin.service.parse_url.side_effect = stalled_parse
    result = await asyncio.wait_for(
        plugin.llm_interpret_post(_event(reply_id=None), url=POST_A), timeout=1
    )

    assert "解读超时" in result
    plugin.service.parse_url.assert_awaited_once_with(POST_A)
    plugin.interpret_service.answer.assert_not_awaited()
