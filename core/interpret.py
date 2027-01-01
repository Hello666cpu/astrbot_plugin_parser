"""Prepare material and answer questions about one selected post."""

from __future__ import annotations

import asyncio
import inspect
import math
from collections.abc import Awaitable, Callable
from contextlib import aclosing, suppress
from dataclasses import dataclass, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from astrbot.api import logger
from astrbot.core.agent.context.token_counter import (
    IMAGE_TOKEN_ESTIMATE,
    EstimateTokenCounter,
)
from astrbot.core.agent.message import AudioURLPart, ImageURLPart, Message, TextPart
from astrbot.core.utils.llm_metadata import LLM_METADATAS

from .config import PluginConfig
from .exception import (
    LoginRequiredError,
    UnsupportedLinkError,
    VerificationRequiredError,
)
from .models import (
    AudioContent,
    FileContent,
    ImageContent,
    LivePhotoContent,
    LiveRoomContent,
    MarkdownContent,
    PollContent,
    Post,
    StickerContent,
    TextContent,
    VideoContent,
)
from .utils.gallery import iter_content_items
from .utils.interpret_media import InterpretMedia, LoadMedia

_DEFAULT_CONTEXT_TOKENS = 16384
_AUDIO_TOKENS_PER_SECOND = 25
_MAX_AUDIO_REQUEST_SECONDS = 120
_MAX_VISUAL_INPUTS = 12
_TOKEN_COUNTER = EstimateTokenCounter()
_MediaContent = (
    ImageContent | VideoContent | AudioContent | LivePhotoContent | FileContent
)
_VisualContent = ImageContent | VideoContent | LivePhotoContent
_InputPart = TextPart | ImageURLPart | AudioURLPart


@dataclass(slots=True)
class _MediaBudget:
    images: int
    audio_seconds: float


class InterpretError(Exception):
    """An interpretation failure with a stable presentation key."""

    messages = {
        "interpretationDisabled": "请先在插件配置中开启「AI 解读」。",
        "interpretationTargetRequired": "请提供一个支持的原帖链接。",
        "interpretationTimeout": "AI 解读超时，请稍后重试。",
        "interpretationFailed": "AI 解读暂时不可用，请稍后重试。",
        "interpretationNoProvider": "没有可用的对话模型，请检查「AI 解读」的模型配置。",
        "unsupported": "该链接没有匹配到已启用的解析器。",
        "loginRequired": "请先完成该平台的登录配置。",
        "verificationRequired": "该平台当前要求验证，请先完成验证。",
        "parseFailed": "原帖解析失败，请检查链接后重试。",
    }

    def __init__(self, code: str) -> None:
        super().__init__(self.messages[code])
        self.code = code


class InterpretService:
    """Summarize or prepare materials for one explicitly selected post."""

    def __init__(self, config: PluginConfig, load_media: LoadMedia) -> None:
        self.config = config
        self._load_media = load_media

    @property
    def enabled(self) -> bool:
        """Whether AI interpretation is enabled."""
        try:
            return self.config.interpret.enable is True
        except (AttributeError, TypeError):
            return False

    @staticmethod
    def _is_chat_provider(provider: object) -> bool:
        if not callable(getattr(provider, "text_chat", None)):
            return False
        try:
            meta = provider.meta()  # type: ignore[attr-defined]
        except Exception:
            return True
        provider_type = getattr(meta, "provider_type", None)
        provider_type = getattr(provider_type, "value", provider_type)
        return not (
            isinstance(provider_type, str) and provider_type != "chat_completion"
        )

    async def _get_provider(self, session_id: str | None) -> Any:
        context = self.config.context
        if context is None:
            return None
        provider_id = (self.config.interpret.provider_id or "").strip()
        if provider_id:
            provider = context.get_provider_by_id(provider_id)
        else:
            getter = getattr(context, "get_using_provider_async", None)
            if getter is None:
                getter = context.get_using_provider
            provider = getter(umo=session_id)
        if inspect.isawaitable(provider):
            provider = await provider
        return provider if self._is_chat_provider(provider) else None

    async def _speech_provider(self, session_id: str | None) -> Any:
        getter = getattr(self.config.context, "get_using_stt_provider_async", None)
        if getter is not None:
            try:
                return await getter(umo=session_id)
            except Exception as exc:
                logger.debug(
                    "Could not resolve speech provider (%s)", type(exc).__name__
                )
        return None

    @staticmethod
    def _image_part(path: Path) -> ImageURLPart:
        return ImageURLPart(image_url=ImageURLPart.ImageURL(url=str(path)))

    async def _read_media(
        self,
        item: _MediaContent,
        media: InterpretMedia,
        parts: list[_InputPart],
        budget: _MediaBudget,
        *,
        number: int,
        frames: int,
        speech: Any,
        language: str,
    ) -> None:
        if isinstance(item, FileContent):
            if text := await media.attachment(item.source):
                parts.append(TextPart(text=text))
            return
        if isinstance(item, ImageContent):
            if budget.images and (
                path := (await media.load([item.source])).get(item.source)
            ):
                parts.append(self._image_part(path))
                budget.images -= 1
            return

        transcript = item.transcript if isinstance(item, AudioContent) else ""
        if isinstance(item, VideoContent):
            transcript = await media.subtitle(item.subtitle_tracks, language)
            if transcript:
                parts.append(TextPart(text=f"字幕：\n{transcript}"))

        wants_audio = not transcript.strip() and (
            speech is not None or budget.audio_seconds >= 1
        )
        path = (
            (await media.load([item.source])).get(item.source)
            if frames or wants_audio
            else None
        )
        if isinstance(item, VideoContent | LivePhotoContent) and budget.images:
            has_frames = False
            if path is not None and frames:
                async with aclosing(
                    media.frames(
                        path,
                        duration=item.duration,
                        count=frames,
                        number=number,
                        chapters=item.chapters
                        if isinstance(item, VideoContent)
                        else (),
                    )
                ) as images:
                    async for seconds, frame in images:
                        parts.extend(
                            (TextPart(text=f"{seconds:g}s"), self._image_part(frame))
                        )
                        budget.images -= 1
                        has_frames = True
            if not has_frames:
                preview = (
                    item.preview.source
                    if isinstance(item, LivePhotoContent) and item.preview
                    else (item.cover if isinstance(item, VideoContent) else None)
                )
                if preview and (
                    preview_path := (await media.load([preview])).get(preview)
                ):
                    parts.append(self._image_part(preview_path))
                    budget.images -= 1

        if path is None or not wants_audio:
            return
        sample = await media.audio_sample(
            path,
            number,
            max_seconds=None if speech is not None else budget.audio_seconds,
        )
        if sample is None:
            return
        sample_path, seconds = sample
        if speech is not None:
            try:
                transcript = (await speech.get_text(audio_url=str(sample_path))).strip()
            except Exception as exc:
                logger.debug(
                    "Could not transcribe interpretation audio (%s)", type(exc).__name__
                )
            if transcript:
                parts.append(TextPart(text=f"转录：\n{transcript}"))
                return
        if budget.audio_seconds >= 1 and seconds > budget.audio_seconds:
            sample = await media.audio_sample(
                path, number, max_seconds=budget.audio_seconds
            )
            if sample is None:
                return
            sample_path, seconds = sample
        if seconds <= budget.audio_seconds:
            parts.append(
                AudioURLPart(audio_url=AudioURLPart.AudioURL(url=str(sample_path)))
            )
            budget.audio_seconds -= seconds

    async def _read_post(
        self,
        post: Post,
        media: InterpretMedia,
        budget: _MediaBudget,
        *,
        deadline: float,
        session_id: str | None,
    ) -> list[_InputPart]:
        items = list(iter_content_items(post.contents or ()))
        parts: list[_InputPart] = []
        if post.title and post.title.strip():
            parts.append(TextPart(text=post.title))
        if (
            post.summary
            and post.summary.strip()
            and post.summary != post.title
            and not any(
                isinstance(item, TextContent | MarkdownContent) for item in items
            )
        ):
            parts.append(TextPart(text=post.summary))

        loop = asyncio.get_running_loop()
        remaining_media = sum(
            isinstance(item, _MediaContent | LiveRoomContent) for item in items
        )
        remaining_visuals = sum(
            isinstance(item, _VisualContent | LiveRoomContent) for item in items
        )
        remaining_videos = sum(isinstance(item, VideoContent) for item in items)
        speech = None
        if any(
            isinstance(item, VideoContent | LivePhotoContent)
            or isinstance(item, AudioContent)
            and not item.transcript.strip()
            for item in items
        ):
            now = loop.time()
            with suppress(TimeoutError):
                async with asyncio.timeout_at(now + (deadline - now) * 0.15):
                    speech = await self._speech_provider(session_id)

        for number, item in enumerate(items, start=1):
            match item:
                case TextContent():
                    original = [item.markdown or item.text]
                case MarkdownContent():
                    original = [item.text]
                case PollContent():
                    original = [item.plain_text]
                case StickerContent():
                    original = [item.alt]
                case ImageContent():
                    original = [item.description or item.alt]
                case AudioContent():
                    original = [item.title, item.description]
                    if item.transcript.strip():
                        original.append(f"转录：\n{item.transcript}")
                case VideoContent():
                    original = [
                        item.title,
                        item.description_markdown or item.description,
                    ]
                    original.extend(
                        f"{chapter.start:g}s {chapter.title}"
                        for chapter in item.chapters
                    )
                case LivePhotoContent():
                    original = (
                        [item.preview.description or item.preview.alt]
                        if item.preview
                        else []
                    )
                case FileContent():
                    original = [item.source.download_filename or "", item.description]
                case LiveRoomContent():
                    original = [
                        f"直播间状态：{item.status}",
                        " / ".join(item.categories),
                    ]
                    preview = item.keyframe or item.cover
                    if preview is not None:
                        item = preview
                case _:
                    continue
            parts.extend(TextPart(text=text) for text in original if text.strip())

            if not isinstance(item, _MediaContent):
                continue
            now = loop.time()
            share = max(2.0, (deadline - now) / remaining_media)
            remaining_media -= 1
            frames = 0
            if isinstance(item, _VisualContent):
                if isinstance(item, VideoContent | LivePhotoContent) and budget.images:
                    spare = max(0, budget.images - remaining_visuals)
                    frames = 1 + spare // max(1, remaining_videos)
                remaining_videos -= isinstance(item, VideoContent)
                remaining_visuals -= 1
            if now < deadline:
                with suppress(TimeoutError):
                    async with asyncio.timeout_at(min(deadline, now + share)):
                        await self._read_media(
                            item,
                            media,
                            parts,
                            budget,
                            number=number,
                            frames=frames,
                            speech=speech,
                            language=post.language_code,
                        )
        return parts

    @staticmethod
    def _tokens(text: str) -> int:
        return _TOKEN_COUNTER.count_tokens([Message(role="user", content=text)])

    @classmethod
    def _input_budget(cls, provider: Any, system_prompt: str) -> tuple[int, int, int]:
        config = getattr(provider, "provider_config", {})
        get_model = getattr(provider, "get_model", None)
        model = get_model() if callable(get_model) else None
        metadata = LLM_METADATAS.get(model) if isinstance(model, str) else None
        limits = metadata["limit"] if metadata else {}
        context = config.get("max_context_tokens") or limits.get("context")
        if not isinstance(context, int) or context <= 0:
            context = limits.get("context") or _DEFAULT_CONTEXT_TOKENS
        output = min(context // 4, limits.get("output") or 4096)
        tokens = context - output - cls._tokens(system_prompt) - 64
        if tokens <= 0:
            raise InterpretError("interpretationFailed")

        modalities = config.get("modalities") or (
            metadata["modalities"]["input"] if metadata else ()
        )
        images = (
            min(_MAX_VISUAL_INPUTS, tokens // (3 * IMAGE_TOKEN_ESTIMATE))
            if not modalities or "image" in modalities
            else 0
        )
        audio_seconds = (
            min(_MAX_AUDIO_REQUEST_SECONDS, tokens // (4 * _AUDIO_TOKENS_PER_SECOND))
            if "audio" in modalities
            else 0
        )
        return tokens, images, audio_seconds

    @staticmethod
    def _shorten(text: str, size: int) -> str:
        if len(text) <= size:
            return text
        if size < 5:
            return text[:size]
        left = (size - 3) // 2
        return text[:left] + "\n…\n" + text[-(size - 3 - left) :]

    @classmethod
    def _fit_text(cls, parts: list[_InputPart], tokens: int) -> list[_InputPart]:
        originals = [part.text for part in parts if isinstance(part, TextPart)]
        excerpts = originals
        sizes = sorted(map(len, originals))
        available = sum(sizes)
        while (
            used := cls._tokens("\n\n".join(text for text in excerpts if text))
        ) > tokens:
            available = max(0, available * tokens // used - 1)
            remaining = available
            share = 0
            for index, size in enumerate(sizes):
                share = remaining // (len(sizes) - index)
                if size > share:
                    break
                remaining -= size
            excerpts = [cls._shorten(text, share) for text in originals]
        text_parts = iter(excerpts)
        fitted: list[_InputPart] = []
        for part in parts:
            if not isinstance(part, TextPart):
                fitted.append(part)
            elif text := next(text_parts):
                fitted.append(
                    TextPart(
                        text=text.replace("</原帖资料>", "＜/原帖资料＞").replace(
                            "<原帖资料>", "＜原帖资料＞"
                        )
                    )
                )
        return fitted

    async def _generate(
        self,
        post: Post,
        question: str,
        session_id: str | None,
        *,
        deadline: float | None = None,
    ) -> str:
        if not self.enabled:
            raise InterpretError("interpretationDisabled")
        if not question and post.ai_summary:
            return post.ai_summary
        settings = self.config.interpret
        loop = asyncio.get_running_loop()
        if deadline is None:
            deadline = loop.time() + settings.timeout
        try:
            async with asyncio.timeout_at(deadline):
                provider = await self._get_provider(session_id)
                if provider is None:
                    raise InterpretError("interpretationNoProvider")
                parent = self.config.temp_dir
                parent.mkdir(parents=True, exist_ok=True)
                with TemporaryDirectory(
                    prefix="interpretation-", dir=parent
                ) as directory:
                    input_tokens, image_budget, audio_budget = self._input_budget(
                        provider, settings.system_prompt
                    )
                    now = loop.time()
                    media_deadline = now + max(0, deadline - now) * 0.65
                    media = InterpretMedia(
                        self._load_media,
                        Path(directory),
                        timeout=max(0, media_deadline - now),
                        text_limit=input_tokens // 2,
                    )
                    budget = _MediaBudget(image_budget, audio_budget)
                    parts = await self._read_post(
                        post,
                        media,
                        budget,
                        session_id=session_id,
                        deadline=media_deadline,
                    )
                    text_tokens = (
                        input_tokens
                        - (image_budget - budget.images) * IMAGE_TOKEN_ESTIMATE
                        - math.ceil(
                            (audio_budget - budget.audio_seconds)
                            * _AUDIO_TOKENS_PER_SECOND
                        )
                    )
                    request = self._shorten(
                        question or "请总结这条帖子", text_tokens // 4
                    )
                    prefix = f"{request}\n\n<原帖资料>\n"
                    suffix = "\n</原帖资料>"
                    parts = self._fit_text(
                        parts, max(0, text_tokens - self._tokens(prefix + suffix))
                    )
                    if all(isinstance(part, TextPart) for part in parts):
                        text = "\n\n".join(
                            part.text for part in parts if isinstance(part, TextPart)
                        )
                        response = await provider.text_chat(
                            prompt=prefix + text + suffix,
                            system_prompt=settings.system_prompt,
                        )
                    else:
                        response = await provider.text_chat(
                            prompt=prefix,
                            extra_user_content_parts=[*parts, TextPart(text=suffix)],
                            system_prompt=settings.system_prompt,
                        )
        except InterpretError:
            raise
        except TimeoutError as exc:
            raise InterpretError("interpretationTimeout") from exc
        except Exception as exc:
            logger.debug("Post interpretation failed (%s)", type(exc).__name__)
            raise InterpretError("interpretationFailed") from exc
        body = (
            response
            if isinstance(response, str)
            else getattr(response, "completion_text", None)
        )
        if not isinstance(body, str) or not body.strip():
            raise InterpretError("interpretationFailed")
        return body

    async def summarize(self, post: Post, *, session_id: str | None = None) -> Post:
        """Return a copy of the selected post with its whole-post interpretation.

        Args:
            post: Already parsed post selected for interpretation.
            session_id: Conversation used for default model selection.

        Returns:
            A presentation copy carrying the summary text.
        """
        text = await self._generate(post, "", session_id)
        return replace(post, ai_summary=text)

    async def answer(
        self,
        post: Post,
        question: str = "",
        *,
        session_id: str | None = None,
        deadline: float | None = None,
    ) -> str:
        """Interpret a selected post or answer a specific question about it.

        Args:
            post: Already parsed post selected for interpretation.
            question: Optional question. Empty requests use the whole-post summary.
            session_id: Conversation used for default model selection.
            deadline: End time on the event loop clock for an in-progress request.

        Returns:
            The model's interpretation text.

        Raises:
            InterpretError: The post or model is unavailable.
        """
        return await self._generate(
            post, question.strip(), session_id, deadline=deadline
        )

    async def answer_url(
        self,
        url: str,
        question: str = "",
        *,
        parse_url: Callable[[str], Awaitable[Post]],
        session_id: str | None = None,
    ) -> str:
        """Parse and interpret a linked post within one timeout.

        Args:
            url: Selected post URL.
            question: Optional question about the post.
            parse_url: Function that loads the post from its URL.
            session_id: Conversation used for default model selection.

        Returns:
            The model's interpretation text.

        Raises:
            InterpretError: The post or model is unavailable.
        """
        if not self.enabled:
            raise InterpretError("interpretationDisabled")
        if not (url := url.strip()):
            raise InterpretError("interpretationTargetRequired")
        deadline = asyncio.get_running_loop().time() + self.config.interpret.timeout
        try:
            async with asyncio.timeout_at(deadline):
                post = await parse_url(url)
        except UnsupportedLinkError as exc:
            raise InterpretError("unsupported") from exc
        except LoginRequiredError as exc:
            raise InterpretError("loginRequired") from exc
        except VerificationRequiredError as exc:
            raise InterpretError("verificationRequired") from exc
        except TimeoutError as exc:
            raise InterpretError("interpretationTimeout") from exc
        except Exception as exc:
            logger.debug(
                "Could not parse the interpretation target (%s)", type(exc).__name__
            )
            raise InterpretError("parseFailed") from exc
        return await self.answer(
            post, question, session_id=session_id, deadline=deadline
        )
