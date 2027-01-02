"""Parse public Coolapk feed posts and search feeds."""

import base64
import hashlib
import json
import secrets
from asyncio import to_thread
from pathlib import Path
from re import Match, fullmatch
from time import time
from typing import Any, ClassVar
from urllib.parse import parse_qs, urlsplit

from aiohttp import ClientError
from astrbot.api import logger
from bs4 import BeautifulSoup
from bs4.element import Tag

from ..config import PluginConfig
from ..downloaders import AiohttpDownloader
from ..exception import ContentUnavailableError, ParseException
from ..models import (
    Author,
    Comment,
    Content,
    GalleryContent,
    ImageContent,
    MediaSource,
    Platform,
    Post,
    StickerContent,
    TextContent,
)
from ..utils.article import article_contents
from ..utils.comments import comment_media_url, parse_comment_id, split_comment_body
from ..utils.counts import parse_count
from ..utils.webpage import MOBILE_PAGE_HEADERS, fetch_public_page
from .base import BaseParser, handle

_FEED_URL = (
    r"(?<![\w.@/%=-])(?:https?://)?(?:www\.|m\.)?coolapk(?:1s)?\.com/feed/"
    r"(?P<id>[1-9][0-9]{0,19})/?(?=$|[\s?#<>\"'\])，。！？；、])"
)
_ORIGIN = "https://www.coolapk.com"
_PUBLIC_HOST = "www.coolapk1s.com"
_IMAGE_HOSTS = ("image.coolapk.com", "avatar.coolapk.com")
_STICKER_HOST = "static.coolapk.com"
_IMAGE_PROXY = "https://image.coolapk1s.com/proxy?"
_IMAGE_HEADERS = {**MOBILE_PAGE_HEADERS, "Referer": f"{_ORIGIN}/"}
_FEED_AUTHOR_VALUES = (True, 1, "1")
_SEARCH_URL = "https://api.coolapk.com/v6/search"
_PACKAGE = "com.coolapk.market"
_APP_VERSION = "16.7.5"
_APP_CODE = 2612081
_DEVICE_FILE = "coolapk_device.txt"
# shortcut: token table tied to Coolapk 16.7.5/2612081, re-extract from libauth.so when API rejects it.
_AUTH_BLOB = (
    b"TTBUOFQsQ0ElLUMkWDEjQSEsUyEmLDNAUy1DPFYuIy0iMUM5IzBUJFctMykhMUQ1JS1DOSUxMzhQLVMwV00sIyhSMTQsWTFD"
    b"RFEwQ0RVMSQkUS0jKSMtJDhYLVQkUjEzKSQsM0BVLTQwUi00NSMsM2BXLVMlJC1DNFlNLCQ0WTEzLSQxQ0EhLEMlIjEzKFcw"
    b"Mz0lLiNEVzEjPSYuNDkkLFMwVixTKFktQzhXLFMsWC4jLSYtU2BTTTA0LFEuMzhTLjMhIjFDMFMsI0BVLCQkUCwzJSIsIzBS"
    b"MEM8UCxELSItI2BQLUQoUy0jLFMsIyUkMFQwVk0tRCxYMTMlJC40NSEwU0RQLFMhIi0kNSMwU2BQLjNgUywjOFEsNCxTLEMw"
    b"WCxULSEtIyRTLDNBIy00JFZNMUMsUDBEJFgtNC0kLDQkWC1DMFMxRCkjLVM0VixTMFgxIy0mLVMxJS0zJFQxM2BQLSQ4WTBD"
    b"MFMuI0UhTSwzPFgtRDBRMDNEUS0jOFYuJDklMSQ0UzAzNSMwRDkkMTMkVSxUMFQtRCxYMTNFIyxELFYsIzUhLiQ0V00xNCxV"
    b"LCM0Vy4zJFUxNCxTLFQ4Vy4jYFYxJDUjLUMwUzFDPFIsM0ElLDMsVDA0OSMuNCkmLEQkVixEMSJNLTMoUiwzLFctU0RQLiQw"
    b"VTFDJSUwUykjMUMhIy0zISUsI0EjMTMwUS1UNFcxRDElLUQtJS4kNFIsIzhZTTBTYFEwQyRYLSMlIS40LFgsVDRZLUQoWTBD"
    b"QFYtRCxWLjNEVDBDMFktNDUlLFQ4VS1UJFgwMzRWLDQ4UU0wQy0mLUQ4WS1TMSMsUyUiMUNAUSxULFYuI0RULiMsWDFELFMx"
    b"I2BQLVM0WS4kOFcwM0RXLVMoWC0jKFExLCM0VixTNFAtRDRWLUQlJC1TJFAwNCxgYA"
)
_SEARCH_USER_AGENT = (
    "Dalvik/2.1.0 (Linux; U; Android 16; 23113RKC6C Build/AQ3A.250226.002) "
    "(#Build; Redmi; 23113RKC6C; AQ3A.250226.002; HyperOS_3.0; 3.0.1.0) "
    f"+CoolMarket/{_APP_VERSION}-{_APP_CODE}-universal"
)
_BASE64_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
_SEARCH_HEADERS = {
    "X-Sdk-Int": "35",
    "X-Sdk-Locale": "zh-CN",
    "X-App-Mode": "universal",
    "X-App-Channel": "coolapk",
    "X-App-Id": _PACKAGE,
    "X-App-Version": _APP_VERSION,
    "X-App-Code": str(_APP_CODE),
    "X-Api-Version": "16",
    "X-App-Supported": str(_APP_CODE),
    "X-Dark-Mode": "0",
    "X-Requested-With": "XMLHttpRequest",
    "User-Agent": _SEARCH_USER_AGENT,
}


def _load_device_id(data_dir: Path) -> str:
    """Load this installation's device id, persisting a random one on first use."""
    path = data_dir / _DEVICE_FILE
    try:
        device_id = path.read_text(encoding="ascii").strip()
    except (OSError, UnicodeError):
        device_id = ""
    if device_id:
        return device_id
    device_id = base64.b64encode(secrets.token_bytes(103)).decode().rstrip("=")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(device_id, encoding="ascii")
    except OSError:
        logger.warning("无法持久化酷安设备标识，本次运行使用临时标识")
    return device_id


def _make_token(device_id: str, timestamp: int | None = None) -> str:
    """Build a Coolapk v3 app token using the extracted APK table."""
    import bcrypt

    initial = int(time()) if timestamp is None else timestamp
    for offset in range(30):
        current = initial + offset
        index = ((current + _APP_CODE) % 100) * 4 + 0x80
        segment = base64.b64decode(_AUTH_BLOB[index : index + 0x80])
        digest = hashlib.md5(device_id.encode()).hexdigest().encode()
        plain = (
            _PACKAGE.encode()
            + b"&"
            + segment
            + b"&"
            + digest
            + b"&"
            + str(current).encode()
            + b"&"
            + str(_APP_CODE).encode()
        )
        password = hashlib.md5(base64.b64encode(plain)).hexdigest().encode()
        salt = base64.b64encode(
            f"{current:x}/{hashlib.md5(plain).hexdigest()}".encode()
        ).decode()[:22]
        alphabet = _BASE64_ALPHABET
        shift = (alphabet.index(salt[-1]) - 5) % 64
        setting = f"$2y$10${salt[:-1]}{alphabet[shift]}".encode()
        try:
            hashed = bcrypt.hashpw(password, setting)
        except ValueError:
            continue
        if hashed.startswith(b"$2b$"):
            hashed = b"$2y$" + hashed[4:]
        return "v3" + base64.b64encode(hashed).decode().rstrip("=")
    raise ValueError("Coolapk token generation failed")


class CoolapkParser(BaseParser):
    """Read public feed details and the first page of replies."""

    platform: ClassVar[Platform] = Platform("coolapk", "酷安")

    def __init__(self, config: PluginConfig):
        super().__init__(config)
        self._device_id = _load_device_id(self.data_dir)
        self.downloader = AiohttpDownloader(
            config, proxy=self.proxy, trusted_hosts=(*_IMAGE_HOSTS, _STICKER_HOST)
        )
        self._resources.push_async_callback(self.downloader.close)

    async def search(
        self, keyword: str, *, page: int = 1, count: int = 10
    ) -> list[Post]:
        """搜索酷安公开动态。

        Args:
            keyword: 搜索关键词。
            page: 从 1 开始的页码；接口每页固定约 20 条。
            count: 期望条数；固定页接口保留整页，不使用该值裁剪。

        Returns:
            按接口顺序去重后的动态候选，候选正文为 None。

        Raises:
            ContentUnavailableError: 搜索请求失败或令牌生成失败。
            ParseException: 搜索响应无效。
        """
        keyword = keyword.strip()
        if not keyword or count <= 0:
            return []
        page = max(page, 1)
        try:
            token = await to_thread(_make_token, self._device_id)
        except (ImportError, ValueError) as exc:
            raise ContentUnavailableError("酷安搜索暂不可用") from exc
        headers = {
            **_SEARCH_HEADERS,
            "X-App-Device": self._device_id,
            "X-App-Token": token,
        }
        params = {
            "type": "feed",
            "feedType": "all",
            "sort": "default",
            "searchValue": keyword,
            "page": page,
            "showAnonymous": -1,
        }
        try:
            async with self.session.get(
                _SEARCH_URL,
                params=params,
                headers=headers,
                allow_redirects=False,
            ) as response:
                status = response.status
                if status == 429:
                    raise ContentUnavailableError("酷安搜索请求过于频繁，请稍后再试")
                if status == 567:
                    raise ContentUnavailableError("酷安搜索触发平台风控")
                if status != 200:
                    raise ContentUnavailableError(f"酷安搜索请求失败（HTTP {status}）")
                body = await response.read()
        except (ClientError, TimeoutError) as exc:
            raise ContentUnavailableError("酷安搜索暂不可用") from exc
        try:
            payload = json.loads(body)
        except (ValueError, RecursionError) as exc:
            raise ParseException("酷安搜索返回了无效数据") from exc
        if not isinstance(payload, dict) or not isinstance(
            rows := payload.get("data"), list
        ):
            raise ParseException("酷安搜索返回了无效数据")

        results: list[Post] = []
        seen: set[str] = set()
        for row in rows:
            post = self._build_search_post(row)
            if (
                post is None
                or (source_id := post.source_id) is None
                or source_id in seen
            ):
                continue
            seen.add(source_id)
            results.append(post)
        return results

    def _build_search_post(self, row: object) -> Post | None:
        """Normalize one Coolapk search feed without loading its detail page."""
        if not isinstance(row, dict):
            return None
        entity_type = row.get("entityType")
        if isinstance(entity_type, str) and entity_type and entity_type != "feed":
            return None
        raw_id = row.get("id")
        if type(raw_id) is int:
            post_id = str(raw_id)
        elif isinstance(raw_id, str):
            post_id = raw_id.strip()
        else:
            return None
        if not fullmatch(r"[1-9][0-9]{0,19}", post_id):
            return None

        lines: list[str] = []
        if isinstance(message := row.get("message"), str) and message.strip():
            soup = BeautifulSoup(message, "html.parser")
            for line in soup.get_text("\n").splitlines():
                cleaned = " ".join(line.replace("查看更多", "").split())
                if cleaned:
                    lines.append(cleaned)
        first_line = lines[0] if lines else ""
        summary = " ".join(lines)
        if len(summary) > 200:
            summary = summary[:200] + "…"

        username = row.get("username")
        name = username.strip() if isinstance(username, str) else ""
        title = row.get("message_title")
        title = " ".join(title.split()) if isinstance(title, str) else ""
        if not title:
            title = first_line
        if not title and isinstance(fallback_title := row.get("title"), str):
            title = " ".join(fallback_title.split())
        if not title:
            title = f"{name}的动态" if name else f"酷安动态 {post_id}"
        if summary == title:
            summary = ""

        author = None
        if name:
            author = Author(
                name,
                avatar=self._media(row.get("userAvatar")),
                source_id=parse_comment_id(row.get("uid")),
            )
        pictures: list[object] = [row.get("message_cover"), row.get("pic")]
        if isinstance(pic_arr := row.get("picArr"), list) and pic_arr:
            pictures.append(pic_arr[0])
        cover = next(
            (media for value in pictures if (media := self._media(value))), None
        )
        return Post(
            platform=self.platform,
            source_id=post_id,
            url=f"{_ORIGIN}/feed/{post_id}",
            title=title,
            summary=summary,
            author=author,
            timestamp=parse_count(row.get("dateline")),
            cover=ImageContent(cover) if cover else None,
            contents=None,
            comment_count=parse_count(row.get("replynum")),
            like_count=parse_count(row.get("likenum")),
            share_count=parse_count(row.get("forwardnum")),
        )

    @handle("coolapk.com/feed/", _FEED_URL)
    @handle("coolapk1s.com/feed/", _FEED_URL)
    async def _parse_feed(self, searched: Match[str]) -> Post:
        post_id = searched["id"]
        url = f"{_ORIGIN}/feed/{post_id}"
        public_url = f"https://{_PUBLIC_HOST}/feed/{post_id}"
        page, _ = await self._fetch_page(f"/feed/{post_id}")
        feed = page.get("feed")
        if str(page.get("id")) != post_id or not isinstance(feed, dict):
            raise ContentUnavailableError("酷安动态不存在或无法公开访问")

        contents = self._read_contents(feed, url, markdown=True)
        title = feed.get("message_title")
        title = title.strip() if isinstance(title, str) else ""
        if not contents and not title and isinstance(feed.get("title"), str):
            title = feed["title"].strip()
        if not contents and not title:
            raise ContentUnavailableError("酷安动态正文不可访问")

        author = None
        if isinstance(name := feed.get("username"), str) and name.strip():
            author = Author(
                name.strip(),
                avatar=self._media(feed.get("userAvatar")),
                source_id=parse_comment_id(feed.get("uid")),
            )
        comments = []
        if self.cfg.collection.max_comments > 0:
            try:
                replies, document = await self._fetch_page(
                    f"/reply/{post_id}", referer=public_url
                )
                if isinstance(rows := replies.get("replies"), list):
                    stickers = self._comment_stickers(document)
                    feed_avatar = author.avatar if author else None
                    comments = [
                        comment
                        for row in rows
                        if (
                            comment := self._read_comment(
                                row, url, stickers, feed_avatar=feed_avatar
                            )
                        )
                        is not None
                    ]
            except (ClientError, TimeoutError, ParseException) as exc:
                logger.debug("Coolapk replies unavailable: %s", exc)

        cover = self._media(feed.get("message_cover"))
        summary = page.get("aiSummary")
        return Post(
            platform=self.platform,
            source_id=post_id,
            url=url,
            title=title,
            summary=summary.strip() if isinstance(summary, str) else "",
            author=author,
            timestamp=parse_count(feed.get("dateline")),
            cover=ImageContent(cover) if cover else None,
            contents=contents,
            comment_count=parse_count(feed.get("replynum")),
            like_count=parse_count(feed.get("likenum")),
            share_count=parse_count(feed.get("forwardnum")),
            comments=comments,
        )

    async def _fetch_page(
        self, path: str, *, referer: str = ""
    ) -> tuple[dict[str, Any], BeautifulSoup]:
        headers = {**MOBILE_PAGE_HEADERS, "Accept": "text/html"}
        if referer:
            headers["Referer"] = referer
        html, final_url = await fetch_public_page(
            self.session,
            f"https://{_PUBLIC_HOST}{path}",
            (_PUBLIC_HOST,),
            headers=headers,
        )
        final = urlsplit(final_url)
        if final.hostname != _PUBLIC_HOST or final.path.rstrip("/") != path:
            raise ContentUnavailableError("酷安分享页跳转到其他内容")
        document = BeautifulSoup(html, "html.parser")
        script = document.find("script", id="__NEXT_DATA__")
        if script is None or script.string is None:
            raise ParseException("酷安分享页缺少正文数据")
        try:
            data = json.loads(script.string)
        except (ValueError, RecursionError) as exc:
            raise ParseException("酷安分享页返回了无效数据") from exc
        match data:
            case {"props": {"pageProps": dict() as page_props}}:
                return page_props, document
            case _:
                raise ParseException("酷安分享页返回了无效数据")

    def _comment_stickers(self, document: BeautifulSoup) -> dict[str, StickerContent]:
        stickers: dict[str, StickerContent] = {}
        for image in document.select("img[alt][src]"):
            token, source = image.get("alt"), image.get("src")
            if (
                not isinstance(token, str)
                or not fullmatch(r"\[[^\[\]\r\n]+\]", token)
                or token in stickers
                or not isinstance(source, str)
            ):
                continue
            if source.startswith(_IMAGE_PROXY):
                params = parse_qs(source.removeprefix(_IMAGE_PROXY))
                source = params.get("url", [""])[0]
            url = comment_media_url(source, (_STICKER_HOST,))
            if url is None:
                continue
            target = urlsplit(url)
            if target.hostname != _STICKER_HOST or not fullmatch(
                r"/emoticons/v[0-9]+/coolapk_emotion_[\w-]+\.png", target.path
            ):
                continue
            media = self.downloader.download(
                url, default_suffix=".png", headers=_IMAGE_HEADERS
            )
            stickers[token] = StickerContent(media, token)
        return stickers

    def _media(self, value: object) -> MediaSource | None:
        url = comment_media_url(value, _IMAGE_HOSTS)
        if url is None or urlsplit(url).hostname not in _IMAGE_HOSTS:
            return None
        return self.downloader.download(
            url, default_suffix=".jpg", headers=_IMAGE_HEADERS
        )

    def _read_contents(
        self, data: dict[str, Any], url: str, *, markdown: bool = False
    ) -> list[Content]:
        def read_inline_image(node: Tag) -> ImageContent | None:
            if node.name != "img":
                return None
            source = self._media(
                node.get("data-src") or node.get("data-original") or node.get("src")
            )
            if source is None:
                return None
            alt = node.get("alt")
            return ImageContent(source, alt=alt.strip() if isinstance(alt, str) else "")

        message = data.get("message")
        contents = article_contents(
            message if isinstance(message, str) else "",
            url,
            (),
            self.downloader,
            markdown=markdown,
            preserve_links=markdown,
            parse_special=read_inline_image,
        )
        if not isinstance(attachments := data.get("picArr"), list):
            return contents
        seen = {item.source.url for item in contents if isinstance(item, ImageContent)}
        images = []
        for attachment in attachments:
            if (source := self._media(attachment)) and source.url not in seen:
                seen.add(source.url)
                images.append(ImageContent(source))
        if len(images) == 1:
            contents.append(images[0])
        elif images:
            contents.append(GalleryContent(tuple(images)))
        return contents

    def _read_comment(
        self,
        row: object,
        url: str,
        stickers: dict[str, StickerContent],
        *,
        feed_avatar: MediaSource | None,
        parent: tuple[str | None, str] | None = None,
    ) -> Comment | None:
        if not isinstance(row, dict):
            return None
        contents = tuple(
            part
            for item in self._read_contents(row, url)
            for part in (
                split_comment_body(item.text, stickers)
                if isinstance(item, TextContent)
                else (item,)
            )
        )
        if not contents:
            return None
        source_id = parse_comment_id(row.get("id"))
        name, target = row.get("username"), row.get("rusername")
        author = name.strip() if isinstance(name, str) else ""
        reply_name = target.strip() if isinstance(target, str) else ""
        reply_id = None
        if parent is not None:
            parent_id, parent_name = parent
            if reply_name and reply_name == parent_name:
                reply_id = parent_id
        replies = ()
        author_replied = False
        if parent is None and isinstance(rows := row.get("replyRows"), list):
            author_replied = any(
                isinstance(child, dict)
                and child.get("isFeedAuthor") in _FEED_AUTHOR_VALUES
                for child in rows
            )
            replies = tuple(
                reply
                for child in rows
                if (
                    reply := self._read_comment(
                        child,
                        url,
                        stickers,
                        feed_avatar=feed_avatar,
                        parent=(source_id, author),
                    )
                )
                is not None
            )
        avatar = self._media(row.get("userAvatar"))
        if avatar is None and row.get("isFeedAuthor") in _FEED_AUTHOR_VALUES:
            avatar = feed_avatar
        return Comment(
            author=author,
            avatar=avatar,
            contents=contents,
            source_id=source_id,
            reply_id=reply_id,
            reply_name=reply_name,
            replies=replies,
            timestamp=parse_count(row.get("dateline")),
            reply_count=parse_count(row.get("replynum")),
            like_count=parse_count(row.get("likenum")),
            author_replied=author_replied,
        )
