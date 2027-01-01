"""Read local media for post interpretation with bounded sampling."""

from __future__ import annotations

import asyncio
import json
import math
import re
import wave
from collections.abc import AsyncGenerator, Iterable
from contextlib import aclosing, suppress
from html import unescape
from pathlib import Path
from typing import Protocol

from PIL import Image, ImageChops, ImageStat

from astrbot.api import logger

from ..models import MediaSource, MediaUpdate, SubtitleTrack, VideoChapter

_MAX_SUBTITLE_BYTES = 256_000
_MAX_ATTACHMENT_BYTES = 8_000_000
_MAX_AUDIO_SECONDS = 90
_MAX_VIDEO_FRAMES = 8
_LOCAL_FORMATS = (
    "mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,avi,mpeg,mpegts,flv,"
    "asf,ogg,mp3,wav,flac,aac,amr,gif,apng,opus"
)
_TEXT_EXTENSIONS = {".txt", ".md", ".csv", ".tsv", ".json", ".log"}
_OFFICE_EXTENSIONS = {".docx", ".xlsx", ".xls", ".pptx"}


async def _run_local_media(program: str, *args: str) -> bytes:
    process = await asyncio.create_subprocess_exec(
        program,
        *args,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        output, _ = await process.communicate()
    except asyncio.CancelledError:
        with suppress(ProcessLookupError):
            process.kill()
        await process.communicate()
        raise
    if process.returncode:
        raise ValueError(f"{program} could not read the selected media")
    return output


def _read_subtitle(path: Path, fmt: str, limit: int) -> str:
    with path.open("rb") as stream:
        data = stream.read(_MAX_SUBTITLE_BYTES + 1)
    partial = len(data) > _MAX_SUBTITLE_BYTES
    text = data[:_MAX_SUBTITLE_BYTES].decode("utf-8-sig", errors="replace")
    cues = []
    if fmt == "json3":
        for event in json.loads(text).get("events", []):
            caption = "".join(
                segment.get("utf8", "") for segment in event.get("segs", ())
            ).strip()
            if caption:
                start = event.get("tStartMs", 0) / 1000
                cues.append(f"[{start:.1f}s] {caption}")
    else:
        for block in re.split(r"\n\s*\n", text.replace("\r\n", "\n")):
            lines = block.splitlines()
            for index, line in enumerate(lines):
                if "-->" not in line:
                    continue
                caption = unescape(re.sub(r"<[^>]*>", "", " ".join(lines[index + 1 :])))
                if caption.strip():
                    cues.append(f"[{line.strip()}] {caption.strip()}")
                break
    content = "\n".join(cues)
    if content and (partial or len(content) > limit):
        return content[:limit] + "\n（字幕节选）"
    return content


def _read_text_attachment(path: Path, suffix: str, limit: int) -> str:
    if path.stat().st_size > _MAX_ATTACHMENT_BYTES:
        return ""
    if suffix in _TEXT_EXTENSIONS:
        with path.open("rb") as stream:
            text = stream.read(limit * 4 + 4).decode("utf-8-sig", errors="replace")
        if "\x00" in text:
            return ""
    elif suffix == ".pdf":
        from pypdf import PdfReader

        with path.open("rb") as stream:
            reader = PdfReader(stream)
            page_limit = min(12, len(reader.pages))
            pages = []
            remaining = limit
            for index in range(page_limit):
                body = (reader.pages[index].extract_text() or "").strip()
                if body:
                    page = f"[第 {index + 1} 页] {body}"
                    pages.append(page[:remaining])
                    remaining -= len(page) + 1
                    if remaining <= 0:
                        break
            text = "\n".join(pages)
            if text and (remaining <= 0 or page_limit < len(reader.pages)):
                text += "\n（附件节选）"
    elif suffix in _OFFICE_EXTENSIONS:
        from markitdown_no_magika import MarkItDown, StreamInfo

        with path.open("rb") as stream:
            text = (
                MarkItDown(enable_plugins=False)
                .convert_stream(stream, stream_info=StreamInfo(extension=suffix))
                .markdown
            )
    else:
        return ""
    text = text.strip()
    if len(text) > limit and "（附件节选）" not in text[-10:]:
        return text[:limit] + "\n（附件节选）"
    return text


def _frame_sections(
    duration: float, count: int, chapters: tuple[VideoChapter, ...]
) -> list[tuple[float, float]]:
    if not math.isfinite(duration) or duration <= 0:
        return [(0, 0)]
    # Grow slowly with duration so long videos leave room for other post media.
    count = min(count, _MAX_VIDEO_FRAMES, 1 + int(math.log2(max(1, duration / 10))))
    boundaries = {0.0, duration}
    for chapter in chapters:
        if 0 <= chapter.start < duration:
            boundaries.add(chapter.start)
            if chapter.end is not None and chapter.start < chapter.end < duration:
                boundaries.add(chapter.end)
    points = sorted(boundaries)
    sections = list(zip(points, points[1:], strict=False))

    if len(sections) > count:
        selected = []
        start = 0
        for index in range(count):
            target = duration * (index + 0.5) / count
            stop = len(sections) - (count - index) + 1
            closest = min(
                range(start, stop),
                key=lambda pos: abs(sum(sections[pos]) / 2 - target),
            )
            selected.append(sections[closest])
            start = closest + 1
        return selected

    shares = [1] * len(sections)
    for _ in range(count - len(sections)):
        longest = max(
            range(len(sections)),
            key=lambda pos: (sections[pos][1] - sections[pos][0]) / shares[pos],
        )
        shares[longest] += 1
    return [
        (
            start + (end - start) * step / share,
            start + (end - start) * (step + 1) / share,
        )
        for (start, end), share in zip(sections, shares, strict=True)
        for step in range(share)
    ]


class LoadMedia(Protocol):
    """Load the selected media sources through their existing download pipeline."""

    def __call__(
        self, *, sources: Iterable[MediaSource], timeout: float | None = None
    ) -> AsyncGenerator[MediaUpdate, None]: ...


class InterpretMedia:
    """Load media and create temporary model inputs."""

    def __init__(
        self, load_media: LoadMedia, directory: Path, *, timeout: float, text_limit: int
    ) -> None:
        self._load_media = load_media
        self.directory = directory
        self.timeout = timeout
        self.text_limit = text_limit

    async def load(self, sources: list[MediaSource]) -> dict[MediaSource, Path]:
        """Resolve distinct sources through the shared media loader.

        Args:
            sources: Deferred assets from the selected post.

        Returns:
            Successfully loaded local files by source.
        """
        if not sources:
            return {}
        paths = {}
        try:
            async with aclosing(
                self._load_media(
                    sources=list(dict.fromkeys(sources)), timeout=self.timeout
                )
            ) as updates:
                async for update in updates:
                    if update.path is not None and update.error is None:
                        paths[update.source] = update.path
        except Exception as exc:
            logger.debug("Could not load interpretation media (%s)", type(exc).__name__)
        return paths

    async def subtitle(self, tracks: tuple[SubtitleTrack, ...], language: str) -> str:
        """Pick a usable subtitle rendition without loading the video.

        Args:
            tracks: The renditions supplied by the post parser.
            language: Optional original language of the post.

        Returns:
            Timestamped subtitle text, or an empty string.
        """
        base_language = language.casefold().split("-", 1)[0]
        candidates = sorted(
            (
                track
                for track in tracks
                if track.format.casefold() in {"vtt", "srt", "json3"}
            ),
            key=lambda track: (
                base_language != track.language.casefold().split("-", 1)[0],
                track.automatic,
                track.format == "json3",
            ),
        )
        for track in candidates[:3]:
            path = (await self.load([track.source])).get(track.source)
            if path is not None:
                try:
                    text = await asyncio.to_thread(
                        _read_subtitle, path, track.format.casefold(), self.text_limit
                    )
                    if text:
                        return text
                except (OSError, AttributeError, TypeError, ValueError) as exc:
                    logger.debug(
                        "Could not read interpretation subtitles (%s)",
                        type(exc).__name__,
                    )
        return ""

    async def frames(
        self,
        path: Path,
        *,
        duration: float,
        count: int,
        number: int,
        chapters: tuple[VideoChapter, ...] = (),
    ) -> AsyncGenerator[tuple[float, Path], None]:
        """Sample still frames from a local video or motion photo.

        Args:
            path: Downloaded video.
            duration: Duration supplied by the parser, if known.
            count: Maximum number of samples.
            number: Media position used to name temporary outputs.
            chapters: Optional chapter boundaries supplied by the parser.

        Yields:
            Timestamp and file for each distinct frame in playback order.
        """
        if count <= 0:
            return
        input_flags = (
            "-protocol_whitelist",
            "file",
            "-format_whitelist",
            _LOCAL_FORMATS,
        )
        if duration <= 0 or not math.isfinite(duration):
            try:
                duration = float(
                    await _run_local_media(
                        "ffprobe",
                        "-v",
                        "error",
                        *input_flags,
                        "-show_entries",
                        "format=duration",
                        "-of",
                        "csv=p=0",
                        str(path.resolve()),
                    )
                )
            except (OSError, ValueError):
                duration = 0
        previews: list[Image.Image] = []
        for index, (start, end) in enumerate(
            _frame_sections(duration, count, chapters)
        ):
            midpoint = (start + end) / 2
            retry = start if end - start <= 2 else start + (end - start) * 0.75
            for attempt, position in enumerate(dict.fromkeys((midpoint, retry))):
                output = self.directory / f"video-{number}-{index}-{attempt}.jpg"
                try:
                    await _run_local_media(
                        "ffmpeg",
                        "-hide_banner",
                        "-v",
                        "error",
                        *input_flags,
                        "-ss",
                        f"{position:.3f}",
                        "-i",
                        str(path.resolve()),
                        "-map",
                        "0:v:0",
                        "-frames:v",
                        "1",
                        "-vf",
                        "scale=960:960:force_original_aspect_ratio=decrease",
                        "-threads",
                        "1",
                        str(output),
                    )
                    with Image.open(output) as frame:
                        thumbnail = frame.resize(
                            (32, 32), Image.Resampling.BOX
                        ).convert("RGB")
                except (OSError, ValueError):
                    continue
                if ImageStat.Stat(thumbnail.convert("L")).extrema[0][1] <= 18:
                    continue
                for previous in previews:
                    difference = ImageStat.Stat(
                        ImageChops.difference(previous, thumbnail)
                    )
                    if max(difference.mean) <= 3 and all(
                        peak <= 24 for _, peak in difference.extrema
                    ):
                        break
                else:
                    previews.append(thumbnail)
                    yield position, output
                    break

    async def audio_sample(
        self, path: Path, number: int, *, max_seconds: float | None = None
    ) -> tuple[Path, float] | None:
        """Prepare up to 90 seconds of local speech audio.

        Args:
            path: Downloaded audio or video.
            number: Media position used to name temporary outputs.
            max_seconds: Remaining audio budget, or None for the per-clip limit.

        Returns:
            The mono WAV path and its actual duration, if audio was extracted.
        """
        output = self.directory / f"audio-{number}.wav"
        duration = (
            _MAX_AUDIO_SECONDS
            if max_seconds is None
            else min(max_seconds, _MAX_AUDIO_SECONDS)
        )
        try:
            await _run_local_media(
                "ffmpeg",
                "-hide_banner",
                "-y",
                "-v",
                "error",
                "-protocol_whitelist",
                "file",
                "-format_whitelist",
                _LOCAL_FORMATS,
                "-i",
                str(path.resolve()),
                "-map",
                "0:a:0",
                "-t",
                str(duration),
                "-ac",
                "1",
                "-ar",
                "16000",
                "-c:a",
                "pcm_s16le",
                str(output),
            )
            with wave.open(str(output), "rb") as sample:
                seconds = sample.getnframes() / sample.getframerate()
        except (EOFError, OSError, ValueError, wave.Error):
            return None
        return (output, seconds) if seconds > 0 else None

    async def attachment(self, source: MediaSource) -> str:
        """Read text from a supported attachment in the selected post.

        Args:
            source: Deferred attachment supplied by the parser.

        Returns:
            A bounded text excerpt, or an empty string for unavailable content.
        """
        name = source.download_filename or ""
        suffix = Path(name).suffix.casefold()
        supported = _TEXT_EXTENSIONS | _OFFICE_EXTENSIONS | {".pdf"}
        if suffix and suffix not in supported:
            return ""
        path = (await self.load([source])).get(source)
        if path is None:
            return ""
        try:
            return await asyncio.to_thread(
                _read_text_attachment,
                path,
                suffix or path.suffix.casefold(),
                self.text_limit,
            )
        except Exception as exc:
            logger.debug(
                "Could not read interpretation attachment (%s)", type(exc).__name__
            )
            return ""
