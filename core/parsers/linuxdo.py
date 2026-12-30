"""Parse Linux DO topics and search public topics through Discourse JSON."""

import asyncio
import json
import time
from contextlib import suppress
from datetime import UTC, datetime
from html import unescape
from re import Match, fullmatch
from typing import ClassVar
from urllib.parse import urlencode, urljoin, urlsplit

from curl_cffi.requests import AsyncSession, BrowserType, RequestsError
from curl_cffi.requests import impersonate as cffi_impersonate
from curl_cffi.requests.exceptions import ImpersonateError

from ..config import PluginConfig
from ..downloaders import AiohttpDownloader
from ..exception import (
    ContentUnavailableError,
    LoginRequiredError,
    ParseException,
    VerificationRequiredError,
)
from ..models import Author, Comment, MediaSource, Platform, Post
from ..utils.article import article_contents
from ..utils.comments import html_comment_content, parse_comment_count, parse_comment_id
from ..utils.cookie import CookieJar
from ..utils.url import is_trusted_https_url
from .base import BaseParser, handle

_ORIGIN = "https://linux.do/"
_AVATAR_CDN_HOST = "cdn.ldstatic.com"
_MEDIA_DOMAINS = ("linux.do", "ldstatic.com")
_SEARCH_COOKIE_NAMES = frozenset({"cf_clearance", "__cf_bm"})


def _clean_text(value: object) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join(unescape(value).split())


def _topic_id(value: object) -> str | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        value = str(value)
    if not isinstance(value, str):
        return None
    topic_id = value.strip()
    return topic_id if fullmatch(r"[1-9][0-9]{0,18}", topic_id) else None


def _parse_timestamp(value: object) -> int | None:
    if not isinstance(value, str) or not (text := value.strip()):
        return None
    if text.endswith(("Z", "z")):
        text = f"{text[:-1]}+00:00"
    try:
        created = datetime.fromisoformat(text)
    except ValueError:
        return None
    if created.tzinfo is None:
        created = created.replace(tzinfo=UTC)
    with suppress(OverflowError, OSError):
        return int(created.timestamp())
    return None


class LinuxDoParser(BaseParser):
    """Read Linux DO topics and search public topics through Discourse JSON."""

    platform: ClassVar[Platform] = Platform("linuxdo", "LinuxDO")
    SEARCH_URL: ClassVar[str] = f"{_ORIGIN}search.json"
    SEARCH_FALLBACK_URL: ClassVar[str] = f"{_ORIGIN}search/query.json"
    SEARCH_PAGE_SIZE: ClassVar[int] = 50
    MAX_SEARCH_PAGE: ClassVar[int] = 10
    MAX_SUMMARY_LENGTH: ClassVar[int] = 200
    # 优先尝试较新的浏览器指纹；实际使用前会按当前 curl_cffi 的 BrowserType
    # 支持列表过滤，兼容不同 curl_cffi 版本，避免出现 ImpersonateError。
    FINGERPRINTS: ClassVar[tuple[str, ...]] = (
        "chrome152",
        "chrome150",
        "chrome151",
        "firefox160",
        "safari2601",
        "safari270",
        "chrome146",
    )
    MAX_FETCH_ATTEMPTS: ClassVar[int] = 14
    FINGERPRINT_RETRY_DELAY: ClassVar[float] = 0.25
    FALLBACK_PAGE_TTL: ClassVar[float] = 300.0

    def __init__(self, config: PluginConfig):
        super().__init__(config)
        self.cookies = CookieJar(config, config.parser.linuxdo, domain="linux.do")
        self.downloader = AiohttpDownloader(config, proxy=self.proxy)
        self._resources.push_async_callback(self.downloader.close)
        self._fallback_keywords: dict[str, float] = {}

    def _json_headers(self) -> dict[str, str]:
        headers = {"Accept": "application/json"}
        user_agent = getattr(self.cfg.parser.linuxdo, "user_agent", "") or ""
        if user_agent := user_agent.strip():
            headers["User-Agent"] = user_agent
        return headers

    @staticmethod
    def _is_cf_challenge(response) -> bool:
        mitigated = response.headers.get("cf-mitigated") or ""
        return mitigated.lower() == "challenge"

    def _impersonations(self) -> tuple[str, ...]:
        """Return browser fingerprints supported by the installed curl_cffi."""
        supported = {item.value for item in BrowserType if isinstance(item.value, str)}
        candidates: list[str] = []
        for name in self.FINGERPRINTS:
            if name in supported and name not in candidates:
                candidates.append(name)
        for attr in (
            "DEFAULT_CHROME",
            "DEFAULT_SAFARI",
            "DEFAULT_FIREFOX",
            "DEFAULT_EDGE",
        ):
            value = getattr(cffi_impersonate, attr, None)
            value = getattr(value, "value", value)
            if (
                isinstance(value, str)
                and value in supported
                and value not in candidates
            ):
                candidates.append(value)
        if not candidates:
            candidates.extend(sorted(supported))
        return tuple(candidates)

    async def _get(self, endpoint: str, headers: dict[str, str]):
        """Fetch a Linux DO JSON endpoint, rotating browser fingerprints on challenge."""
        fingerprints = self._impersonations()
        last_error: RequestsError | ImpersonateError | None = None
        last_response = None
        for attempt in range(self.MAX_FETCH_ATTEMPTS):
            fingerprint = fingerprints[attempt % len(fingerprints)]
            try:
                async with AsyncSession() as session:
                    response = await session.get(
                        endpoint,
                        headers=headers,
                        impersonate=fingerprint,
                        proxy=self.proxy or None,
                        timeout=self.cfg.network.common_timeout,
                        allow_redirects=False,
                    )
            except (RequestsError, ImpersonateError) as exc:
                last_error = exc
            else:
                last_response = response
                if not self._is_cf_challenge(response):
                    return response
            if attempt + 1 < self.MAX_FETCH_ATTEMPTS:
                delay = min(self.FINGERPRINT_RETRY_DELAY * (attempt + 1), 1.0)
                await asyncio.sleep(delay)
        if last_response is not None:
            return last_response
        raise ContentUnavailableError("Linux DO 请求失败") from last_error

    @handle(
        "linux.do/t/",
        r"(?<![\w.@/-])https?://linux\.do/t/(?:(?![0-9]+/)[^/\s?#<>\[\]()]+/)?"
        r"(?P<id>[1-9][0-9]{0,18})(?:\.json)?(?=$|[/\s?#<>\])，。！？])",
    )
    async def _parse_topic(self, searched: Match[str]) -> Post:
        topic_id = searched["id"]
        url = f"{_ORIGIN}t/topic/{topic_id}"
        endpoint = f"{url}.json"
        headers = self._json_headers()
        if cookie := self.cookies.get_cookie_header_for_url(endpoint):
            headers["Cookie"] = cookie
        response = await self._get(endpoint, headers)
        if response.headers.get("cf-mitigated") == "challenge":
            raise VerificationRequiredError("Linux DO 要求完成网页验证")
        if response.status_code == 401 or (
            response.status_code in (301, 302, 303, 307, 308)
            and urlsplit(response.headers.get("Location", "")).path == "/login"
        ):
            raise LoginRequiredError("该 Linux DO 主题需要有效的登录 Cookie")
        if response.status_code in (403, 404, 410):
            raise ContentUnavailableError("Linux DO 主题不存在或当前账号无权访问")
        try:
            topic = json.loads(response.text)
        except (ValueError, RecursionError) as exc:
            raise ParseException("Linux DO 返回了无效的主题数据") from exc

        if (
            not isinstance(topic, dict)
            or str(topic.get("id")) != topic_id
            or topic.get("archetype") == "private_message"
        ):
            raise ContentUnavailableError("Linux DO 主题不存在或不可分享")
        posts = (topic.get("post_stream") or {}).get("posts") or []
        post = next(
            (
                item
                for item in posts
                if isinstance(item, dict) and item.get("post_number") == 1
            ),
            None,
        )
        if not post or not (body := post.get("cooked")):
            raise ContentUnavailableError("Linux DO 主题未返回主帖正文")

        contents = article_contents(
            body,
            url,
            _MEDIA_DOMAINS,
            self.downloader,
            markdown=True,
            preserve_links=True,
        )
        title = topic.get("title") or ""
        name = post.get("display_username") or post.get("name") or post.get("username")
        author = (
            Author(name, avatar=self._avatar(post.get("avatar_template"), url))
            if name
            else None
        )
        timestamp = None
        if isinstance(created_at := post.get("created_at"), str):
            with suppress(ValueError):
                timestamp = int(datetime.fromisoformat(created_at).timestamp())
        comments = []
        for reply in posts:
            match reply:
                case {"post_number": int(number), "cooked": str(html)} if (
                    number > 1 and html
                ):
                    comment = self._read_reply(reply, html, url)
                    if comment is not None:
                        comments.append(comment)
        total = parse_comment_count(topic.get("posts_count"))
        return Post(
            platform=self.platform,
            source_id=topic_id,
            url=url,
            title=title,
            author=author,
            timestamp=timestamp,
            contents=contents,
            comments=comments,
            comment_count=max(0, total - 1) if total is not None else None,
        )

    async def search(
        self, keyword: str, *, page: int = 1, count: int = 10
    ) -> list[Post]:
        """Search public Linux DO topics through the Discourse search endpoint.

        Only Cloudflare verification cookies are forwarded so the request stays
        anonymous and cannot expose account-visible private topics.

        Args:
            keyword: Search phrase.
            page: One-based API page; Discourse returns a fixed 50 items per page.
            count: Requested batch size; fixed-page results are not trimmed.

        Returns:
            Topic candidates in Discourse search order.

        Raises:
            LoginRequiredError: Linux DO requires a valid session Cookie.
            VerificationRequiredError: Linux DO requires browser verification.
            ContentUnavailableError: The search request failed or is unavailable.
            ParseException: The search response is invalid.
        """
        keyword = keyword.strip()
        if not keyword or count <= 0:
            return []
        page = max(page, 1)
        if page > self.MAX_SEARCH_PAGE:
            return []
        fallback_key = keyword.casefold()
        if page > 1:
            expires = self._fallback_keywords.get(fallback_key)
            if expires is not None:
                if expires > time.monotonic():
                    return []
                self._fallback_keywords.pop(fallback_key, None)
        query = urlencode({"q": keyword, "page": page})
        endpoint = f"{self.SEARCH_URL}?{query}"
        headers = self._json_headers()
        if cookie := self._search_cookie_header(endpoint):
            headers["Cookie"] = cookie
        response = await self._get(endpoint, headers)
        fallback_used = False
        if self._is_cf_challenge(response) and page == 1:
            fallback_endpoint = (
                f"{self.SEARCH_FALLBACK_URL}?{urlencode({'term': keyword})}"
            )
            response = await self._get(fallback_endpoint, headers)
            fallback_used = True
        if response.headers.get("cf-mitigated") == "challenge":
            raise VerificationRequiredError("Linux DO 要求完成网页验证")
        if response.status_code == 401 or (
            response.status_code in (301, 302, 303, 307, 308)
            and urlsplit(response.headers.get("Location", "")).path == "/login"
        ):
            raise LoginRequiredError("Linux DO 搜索需要有效的登录 Cookie")
        if response.status_code == 403:
            raise ContentUnavailableError("Linux DO 搜索当前不可用")
        if response.status_code in (404, 410):
            raise ContentUnavailableError("Linux DO 搜索不存在或当前账号无权访问")
        if response.status_code == 429:
            raise ContentUnavailableError("Linux DO 搜索请求过于频繁，请稍后再试")
        if response.status_code != 200:
            raise ContentUnavailableError(
                f"Linux DO 搜索请求失败（HTTP {response.status_code}）"
            )
        try:
            payload = json.loads(response.text)
        except (ValueError, RecursionError) as exc:
            raise ParseException("Linux DO 搜索返回了无效的数据") from exc
        if not isinstance(payload, dict) or not isinstance(
            posts := payload.get("posts"), list
        ):
            raise ParseException("Linux DO 搜索返回了无效的数据")
        if not posts:
            return []
        if not isinstance(topics := payload.get("topics"), list):
            raise ParseException("Linux DO 搜索返回了无效的数据")
        if fallback_used:
            now = time.monotonic()
            self._fallback_keywords = {
                key: expires
                for key, expires in self._fallback_keywords.items()
                if expires > now
            }
            self._fallback_keywords[fallback_key] = now + self.FALLBACK_PAGE_TTL
        topics_by_id: dict[str, dict] = {}
        for topic in topics:
            if not isinstance(topic, dict):
                continue
            if topic.get("archetype") == "private_message":
                continue
            if topic.get("visible") is False:
                continue
            if (topic_id := _topic_id(topic.get("id"))) is not None:
                topics_by_id.setdefault(topic_id, topic)
        results: list[Post] = []
        seen: set[str] = set()
        for post in posts:
            if not isinstance(post, dict):
                continue
            topic_id = _topic_id(post.get("topic_id"))
            if topic_id is None or topic_id in seen:
                continue
            topic = topics_by_id.get(topic_id)
            if topic is None:
                continue
            title = _clean_text(topic.get("title")) or _clean_text(
                topic.get("fancy_title")
            )
            if not title:
                continue
            url = f"{_ORIGIN}t/topic/{topic_id}"
            summary = _clean_text(post.get("blurb"))
            if summary == title:
                summary = ""
            elif len(summary) > self.MAX_SUMMARY_LENGTH:
                summary = summary[: self.MAX_SUMMARY_LENGTH].rstrip() + "…"
            timestamp = _parse_timestamp(post.get("created_at"))
            if timestamp is None:
                timestamp = _parse_timestamp(topic.get("created_at"))
            total = parse_comment_count(topic.get("posts_count"))
            results.append(
                Post(
                    platform=self.platform,
                    contents=None,
                    source_id=topic_id,
                    url=url,
                    title=title,
                    summary=summary,
                    cover=None,
                    author=self._search_author(post, url),
                    timestamp=timestamp,
                    updated_at=_parse_timestamp(topic.get("last_posted_at")),
                    comment_count=max(0, total - 1) if total is not None else None,
                )
            )
            seen.add(topic_id)
        return results

    def _search_cookie_header(self, endpoint: str) -> str:
        parsed = urlsplit(endpoint)
        if not parsed.hostname:
            return ""
        cookies = self.cookies.get(
            parsed.path or "/",
            secure=parsed.scheme == "https",
            domain=parsed.hostname,
        )
        return "; ".join(
            f"{name}={value}"
            for name, value in cookies.items()
            if name in _SEARCH_COOKIE_NAMES or name.startswith("cf_chl_")
        )

    def _search_author(self, post: dict, url: str) -> Author | None:
        name = _clean_text(
            post.get("display_username") or post.get("name") or post.get("username")
        )
        if not name:
            return None
        return Author(
            name,
            avatar=self._avatar(post.get("avatar_template"), url, base_url=_ORIGIN),
        )

    def _avatar(
        self, template: object, referer: str, *, base_url: str | None = None
    ) -> MediaSource | None:
        if not isinstance(template, str) or not template.strip():
            return None
        try:
            url = urljoin(base_url or referer, template.replace("{size}", "288"))
        except ValueError:
            return None
        if not is_trusted_https_url(url, _MEDIA_DOMAINS):
            return None
        parsed = urlsplit(url)
        if parsed.hostname == "linux.do" and parsed.path.startswith("/user_avatar/"):
            url = parsed._replace(netloc=_AVATAR_CDN_HOST).geturl()
        return self.downloader.download(
            url, default_suffix=".jpg", headers={"Referer": referer}
        )

    def _read_reply(self, reply: dict, html: str, url: str) -> Comment | None:
        contents = html_comment_content(html, url, _MEDIA_DOMAINS, self.downloader)
        if not contents:
            return None
        name = (
            reply.get("display_username") or reply.get("name") or reply.get("username")
        )
        timestamp = None
        if isinstance(created := reply.get("created_at"), str):
            with suppress(ValueError, OverflowError, OSError):
                timestamp = int(datetime.fromisoformat(created).timestamp())
        return Comment(
            source_id=parse_comment_id(reply.get("id")),
            author=name if isinstance(name, str) else "",
            avatar=self._avatar(reply.get("avatar_template"), url),
            contents=contents,
            timestamp=timestamp,
            like_count=parse_comment_count(reply.get("reaction_users_count")),
            reply_count=parse_comment_count(reply.get("reply_count")),
        )
