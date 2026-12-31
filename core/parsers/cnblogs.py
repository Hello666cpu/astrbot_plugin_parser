"""Parse public CNBlogs articles."""

import asyncio
import re
from asyncio import timeout
from datetime import datetime, timedelta, timezone
from functools import partial
from html import unescape
from re import Match, fullmatch
from typing import ClassVar
from urllib.parse import urlencode, urljoin, urlsplit

from aiohttp import ClientError
from bs4 import BeautifulSoup
from bs4.element import Tag
from curl_cffi.requests import AsyncSession, BrowserType, RequestsError
from curl_cffi.requests import impersonate as cffi_impersonate
from curl_cffi.requests.exceptions import ImpersonateError

from ..config import PluginConfig
from ..downloaders import AiohttpDownloader
from ..exception import (
    ContentUnavailableError,
    ParseException,
    VerificationRequiredError,
)
from ..models import (
    Author,
    MediaSource,
    Platform,
    Post,
    VideoContent,
)
from ..utils.article import article_contents
from ..utils.comments import comment_media_url
from ..utils.cookie import CookieJar
from ..utils.url import is_trusted_https_url
from ..utils.webpage import fetch_public_page
from .base import BaseParser, handle

_CNBLOGS_TIMEZONE = timezone(timedelta(hours=8))


def _clean_text(value: object) -> str:
    """清理博客园搜索页返回的标题、摘要和作者文本。"""
    if not isinstance(value, str):
        return ""
    return " ".join(unescape(value).split())


def _parse_publish_date(value: object) -> int | None:
    """把搜索页的日期文本转换为北京时间 Unix 时间戳。"""
    if not isinstance(value, str) or not (text := value.strip()):
        return None
    try:
        published = datetime.strptime(text, "%Y-%m-%d").replace(
            tzinfo=_CNBLOGS_TIMEZONE
        )
        return int(published.timestamp())
    except (ValueError, OverflowError, OSError):
        return None


def _parse_fallback_date(value: object) -> int | None:
    """把回退搜索结果中的「发贴时间：YYYY年M月D日」转为北京时间时间戳。"""
    if not isinstance(value, str) or not value:
        return None
    matched = re.search(r"(\d{4})年(\d{1,2})月(\d{1,2})日", value)
    if matched is None:
        matched = re.search(r"(\d{4})-(\d{2})-(\d{2})", value)
    if matched is None:
        return None
    try:
        published = datetime(
            int(matched.group(1)),
            int(matched.group(2)),
            int(matched.group(3)),
            tzinfo=_CNBLOGS_TIMEZONE,
        )
        return int(published.timestamp())
    except (ValueError, OverflowError, OSError):
        return None


def _parse_labeled_count(node: Tag | None) -> int | None:
    """读取「推荐(96)」「评论(59)」等标签内的计数。"""
    if node is None:
        return None
    text = _clean_text(node.get_text(" ", strip=True))
    matched = re.search(r"\(([\d,]+)\)", text) or re.search(r"(\d[\d,]*)", text)
    if matched is None:
        return None
    digits = matched.group(1).replace(",", "")
    return int(digits) if digits.isdecimal() else None


class CNBlogsParser(BaseParser):
    """Read the public article body on CNBlogs."""

    platform: ClassVar[Platform] = Platform("cnblogs", "博客园")
    ARTICLE_ROUTE = (
        r"(?:p/[A-Za-z0-9][\w-]*|articles/[A-Za-z0-9][\w-]*"
        r"|archive/\d{4}/\d{2}/\d{2}/[1-9]\d{0,18})"
    )
    ARTICLE_PATH = (
        rf"/(?P<blog>[\w-]+)/(?P<route>{ARTICLE_ROUTE})(?:\.html)?/?"
    )
    SEARCH_URL = "https://zzkx.cnblogs.com/s/blogpost"
    SEARCH_FALLBACK_URL = "https://www.so.com/s"
    SEARCH_COOKIE_NAMES = frozenset({"zzk-captcha"})
    SEARCH_HEADERS = {
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9",
        "Referer": "https://zzkx.cnblogs.com/",
    }
    SEARCH_FALLBACK_HEADERS = {
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9",
        "Referer": "https://www.so.com/",
    }
    # 优先尝试较新的浏览器指纹；实际使用前按当前 curl_cffi 的 BrowserType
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
    MAX_FETCH_ATTEMPTS: ClassVar[int] = 6
    NO_COOKIE_FETCH_ATTEMPTS: ClassVar[int] = 2
    FINGERPRINT_RETRY_DELAY: ClassVar[float] = 0.2
    MAX_SUMMARY_LENGTH = 200
    VIDEO_HOSTS = (
        "cnblogs.com",
        "www.cnblogs.com",
        "gitee.com",
        "raw.giteeusercontent.com",
    )

    def __init__(self, config: PluginConfig):
        super().__init__(config)
        self.cookies = CookieJar(config, config.parser.cnblogs, "zzkx.cnblogs.com")
        self.downloader = AiohttpDownloader(config, proxy=self.proxy)
        self._resources.push_async_callback(self.downloader.close)
        self.video_downloader = AiohttpDownloader(
            config, proxy=self.proxy, trusted_hosts=self.VIDEO_HOSTS
        )
        self._resources.push_async_callback(self.video_downloader.close)

    @staticmethod
    def _article_key(route: str) -> str:
        """Return the article identifier from a canonical CNBlogs route."""
        if route.startswith(("p/", "articles/")):
            return route.split("/", 1)[1]
        return route.rsplit("/", 1)[-1]

    def _search_cookie_header(self) -> str:
        """Only send the search verification cookie; omit account cookies."""
        parsed = urlsplit(self.SEARCH_URL)
        cookies = self.cookies.get(
            path=parsed.path or "/", domain=parsed.hostname
        )
        return "; ".join(
            f"{name}={value}"
            for name, value in cookies.items()
            if name in self.SEARCH_COOKIE_NAMES
        )

    def _search_headers(self) -> dict[str, str]:
        """Build headers for the official CNBlogs search endpoint."""
        headers = dict(self.SEARCH_HEADERS)
        user_agent = getattr(self.cfg.parser.cnblogs, "user_agent", "") or ""
        if user_agent := user_agent.strip():
            headers["User-Agent"] = user_agent
        if cookie := self._search_cookie_header():
            headers["Cookie"] = cookie
        return headers

    @staticmethod
    def _is_official_verification(response) -> bool:
        """Whether the official search response is the human verification page."""
        html = getattr(response, "text", "") or ""
        soup = BeautifulSoup(html, "html.parser")
        if soup.select_one("#captcha-button") is not None:
            return True
        return (
            "请完成人机验证" in soup.get_text()
            and soup.select_one("#searchResult .searchItem") is None
        )

    @staticmethod
    def _is_fallback_verification(response) -> bool:
        """Whether the fallback search engine response is a verification page."""
        html = getattr(response, "text", "") or ""
        soup = BeautifulSoup(html, "html.parser")
        title = soup.title.get_text(" ", strip=True) if soup.title else ""
        if "安全验证" in title or "访问过于频繁" in title:
            return True
        return not soup.select("li.res-list") and "请输入验证码" in soup.get_text()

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

    async def _get(
        self,
        endpoint: str,
        headers: dict[str, str],
        is_blocked,
        *,
        attempts: int | None = None,
    ):
        """Fetch a search page with rotating browser TLS fingerprints."""
        fingerprints = self._impersonations()
        max_attempts = attempts or self.MAX_FETCH_ATTEMPTS
        last_error: RequestsError | ImpersonateError | TimeoutError | None = None
        last_response = None
        for attempt in range(max_attempts):
            fingerprint = fingerprints[attempt % len(fingerprints)]
            try:
                async with AsyncSession() as session:
                    response = await session.get(
                        endpoint,
                        headers=headers,
                        impersonate=fingerprint,
                        proxy=self.proxy or None,
                        timeout=self.cfg.network.common_timeout,
                        allow_redirects=True,
                    )
            except (RequestsError, ImpersonateError, TimeoutError) as exc:
                last_error = exc
            else:
                last_response = response
                if not is_blocked(response):
                    return response
            if attempt + 1 < max_attempts:
                delay = min(
                    self.FINGERPRINT_RETRY_DELAY * (attempt + 1), 0.6
                )
                await asyncio.sleep(delay)
        if last_response is not None:
            return last_response
        raise ContentUnavailableError("博客园搜索暂不可用") from last_error

    def _canonical_article_url(
        self, value: object
    ) -> tuple[str, str, str] | None:
        """Normalize a search result link to a URL accepted by the article parser."""
        if not isinstance(value, str) or not (raw := value.strip()):
            return None
        try:
            parsed = urlsplit(urljoin("https://www.cnblogs.com/", raw))
        except ValueError:
            return None
        if parsed.scheme not in {"http", "https"} or parsed.hostname not in {
            "cnblogs.com",
            "www.cnblogs.com",
        }:
            return None
        route = fullmatch(self.ARTICLE_PATH, parsed.path)
        if route is None:
            return None
        blog, tail = route["blog"], route["route"]
        canonical = f"https://www.cnblogs.com/{blog}/{tail}.html"
        if not is_trusted_https_url(canonical, ("cnblogs.com",), allow_fragment=False):
            return None
        return canonical, blog, self._article_key(tail)

    async def search(
        self, keyword: str, *, page: int = 1, count: int = 10
    ) -> list[Post]:
        """搜索博客园公开文章。

        官方搜索页使用 curl_cffi 动态轮换浏览器 TLS 指纹重试；若全部指纹仍
        返回人机验证页，则回退到 360 搜索的 cnblogs 站点索引读取公开文章候选。

        Args:
            keyword: 搜索关键词。
            page: 从 1 开始的页码。
            count: 期望返回的条数；搜索页固定每页约 10 条，保留整页有效候选。

        Returns:
            按搜索页顺序排列的公开文章候选。

        Raises:
            VerificationRequiredError: 官方搜索与回退索引均要求人机验证。
            ContentUnavailableError: 搜索请求失败或响应无效。
        """
        keyword = keyword.strip()
        if not keyword or count <= 0:
            return []
        page = max(page, 1)
        query = urlencode({"Keywords": keyword, "pageindex": page})
        has_cookie = bool(self._search_cookie_header())
        official_attempts = (
            self.MAX_FETCH_ATTEMPTS if has_cookie else self.NO_COOKIE_FETCH_ATTEMPTS
        )
        response = await self._get(
            f"{self.SEARCH_URL}?{query}",
            self._search_headers(),
            self._is_official_verification,
            attempts=official_attempts,
        )
        if not self._is_official_verification(response):
            if response.status_code != 200:
                raise ContentUnavailableError(
                    f"博客园搜索暂不可用（HTTP {response.status_code}）"
                )
            return self._parse_official_results(response.text)

        fallback_query = urlencode(
            {"q": f"site:cnblogs.com {keyword}", "pn": page}
        )
        fallback = await self._get(
            f"{self.SEARCH_FALLBACK_URL}?{fallback_query}",
            dict(self.SEARCH_FALLBACK_HEADERS),
            self._is_fallback_verification,
        )
        if self._is_fallback_verification(fallback):
            raise VerificationRequiredError(
                "博客园搜索需要完成网页人机验证；请稍后重试，或在博客园平台配置中"
                "填写浏览器完成验证后的 zzk-captcha Cookie"
            )
        if fallback.status_code != 200:
            raise ContentUnavailableError(
                f"博客园搜索暂不可用（HTTP {fallback.status_code}）"
            )
        return self._parse_fallback_results(fallback.text)

    def _parse_official_results(self, html: str) -> list[Post]:
        """Parse candidates from the official CNBlogs search page."""
        page_soup = BeautifulSoup(html, "html.parser")
        result = page_soup.select_one("#searchResult")
        if result is None:
            raise ContentUnavailableError("博客园搜索页面无效")
        candidates: list[Post] = []
        seen: set[str] = set()
        for item in result.select(".searchItem"):
            link = item.select_one(".searchItemTitle a[href]")
            if link is None:
                continue
            resolved = self._canonical_article_url(link.get("href"))
            if resolved is None:
                continue
            url, blog, article_id = resolved
            if url in seen:
                continue
            title = _clean_text(link.get_text("", strip=True))
            if not title:
                continue
            seen.add(url)
            summary_node = item.select_one(".searchCon")
            summary = (
                _clean_text(summary_node.get_text("", strip=True))
                if summary_node is not None
                else ""
            )
            if summary == title:
                summary = ""
            elif len(summary) > self.MAX_SUMMARY_LENGTH:
                summary = summary[: self.MAX_SUMMARY_LENGTH].rstrip() + "…"
            author_node = item.select_one(".searchItemInfo-userName a")
            author_name = (
                _clean_text(author_node.get_text(" ", strip=True))
                if author_node is not None
                else ""
            )
            profile_url = f"https://www.cnblogs.com/{blog}/"
            if author_node is not None and isinstance(
                href := author_node.get("href"), str
            ):
                candidate = urljoin("https://www.cnblogs.com/", href.strip())
                if is_trusted_https_url(
                    candidate, ("cnblogs.com",), allow_fragment=False
                ):
                    profile_url = candidate
            published_node = item.select_one(".searchItemInfo-publishDate")
            candidates.append(
                Post(
                    platform=self.platform,
                    contents=None,
                    source_id=article_id,
                    title=title,
                    summary=summary,
                    url=url,
                    author=Author(author_name or blog, profile_url=profile_url),
                    timestamp=(
                        _parse_publish_date(
                            published_node.get_text(" ", strip=True)
                        )
                        if published_node is not None
                        else None
                    ),
                    like_count=_parse_labeled_count(
                        item.select_one(".searchItemInfo-good")
                    ),
                    comment_count=_parse_labeled_count(
                        item.select_one(".searchItemInfo-comments")
                    ),
                    view_count=_parse_labeled_count(
                        item.select_one(".searchItemInfo-views")
                    ),
                )
            )
        return candidates

    def _parse_fallback_results(self, html: str) -> list[Post]:
        """Parse canonical CNBlogs articles from the fallback site search."""
        page_soup = BeautifulSoup(html, "html.parser")
        candidates: list[Post] = []
        seen: set[str] = set()
        for item in page_soup.select("li.res-list"):
            link = item.select_one("h3.res-title a") or item.select_one("h3 a")
            if link is None:
                continue
            # 360 结果标题链接带有未加密的原始地址 data-mdurl；不使用跳转地址。
            raw_url = link.get("data-mdurl")
            resolved = self._canonical_article_url(raw_url)
            if resolved is None:
                continue
            url, blog, article_id = resolved
            if url in seen:
                continue
            title = _clean_text(link.get_text("", strip=True))
            if not title:
                continue
            seen.add(url)
            summary_node = (
                item.select_one(".res-list-summary")
                or item.select_one(".res-desc")
            )
            summary = (
                _clean_text(summary_node.get_text("", strip=True))
                if summary_node is not None
                else ""
            )
            if summary == title:
                summary = ""
            elif len(summary) > self.MAX_SUMMARY_LENGTH:
                summary = summary[: self.MAX_SUMMARY_LENGTH].rstrip() + "…"
            author_name = ""
            author_match = re.search(r" - ([^-]+) - 博客园$", title)
            if author_match is not None:
                author_name = _clean_text(author_match.group(1))
            candidates.append(
                Post(
                    platform=self.platform,
                    contents=None,
                    source_id=article_id,
                    title=title,
                    summary=summary,
                    url=url,
                    author=Author(
                        author_name or blog,
                        profile_url=f"https://www.cnblogs.com/{blog}/",
                    ),
                    timestamp=_parse_fallback_date(
                        item.get_text(" ", strip=True)
                    ),
                )
            )
        return candidates

    def _article_component(
        self, node: Tag, *, article_url: str
    ) -> VideoContent | str | None:
        if node.name == "video":
            for candidate in (node, *node.find_all("source", recursive=False)):
                src = candidate.get("src")
                if not isinstance(src, str) or not src.strip():
                    continue
                try:
                    url = urljoin(article_url, src.strip())
                    parsed = urlsplit(url)
                except ValueError:
                    continue
                if parsed.hostname not in self.VIDEO_HOSTS or not is_trusted_https_url(
                    url, self.VIDEO_HOSTS, allow_fragment=False
                ):
                    continue
                extension = parsed.path.rpartition(".")[2].lower()
                if extension in {"webm", "mp4"}:
                    return VideoContent(
                        self.video_downloader.download(
                            url,
                            default_suffix=f".{extension}",
                            headers={"Referer": article_url},
                        ),
                    )
            return None
        if "math" in node.get_attribute_list("class"):
            text = node.get_text().strip()
            if text.startswith(r"\[") and text.endswith(r"\]"):
                # Indented Markdown blocks preserve the LaTeX source literally.
                return (
                    "\n\n"
                    + "\n".join(f"    {line}" for line in text.splitlines())
                    + "\n\n"
                )
            if text.startswith(r"\(") and text.endswith(r"\)"):
                fence = "`" * (1 + max(map(len, re.findall(r"`+", text)), default=0))
                return f"{fence} {text} {fence}"
        return None

    async def _find_author_avatar(
        self, blog: str, article_url: str
    ) -> MediaSource | None:
        author_url = f"https://www.cnblogs.com/{blog}".casefold()
        try:
            async with timeout(3):
                for page_number in range(1, 4):
                    html, _ = await fetch_public_page(
                        self.session,
                        f"https://www.cnblogs.com/sitehome/p/{page_number}",
                        ("cnblogs.com",),
                    )
                    for row in BeautifulSoup(html, "html.parser").select(".post-item"):
                        author = row.select_one("a.post-item-author[href]")
                        if author is None or (
                            str(author["href"]).rstrip("/").casefold() != author_url
                        ):
                            continue
                        image = row.select_one("img.avatar[src]")
                        if image is None:
                            continue
                        url = comment_media_url(image["src"], ("pic.cnblogs.com",))
                        if url and urlsplit(url).hostname == "pic.cnblogs.com":
                            return self.downloader.download(
                                url,
                                default_suffix=".jpg",
                                headers={"Referer": article_url},
                            )
        except (ClientError, TimeoutError, ParseException):
            return None
        return None

    @handle(
        "cnblogs.com/",
        rf"(?<![\w.@/-])https?://(?:www\.)?cnblogs\.com{ARTICLE_PATH}(?=$|[\s?#<>\])，。！？])",
    )
    async def _parse_article(self, searched: Match[str]) -> Post:
        """Extract the main article and its embedded media.

        Args:
            searched: The matched CNBlogs article URL.

        Returns:
            The article and its contents in reading order.
        """
        blog, route_path = searched.group("blog", "route")
        article_id = self._article_key(route_path)
        url = f"https://www.cnblogs.com/{blog}/{route_path}.html"
        html, final_url = await fetch_public_page(self.session, url, ("cnblogs.com",))
        final = urlsplit(final_url)
        route = fullmatch(self.ARTICLE_PATH, final.path)
        if (
            final.hostname not in {"cnblogs.com", "www.cnblogs.com"}
            or route is None
            or route["blog"].casefold() != blog.casefold()
            or self._article_key(route["route"]) != article_id
        ):
            raise ContentUnavailableError("博客园链接未指向同一篇文章")
        page = BeautifulSoup(html, "html.parser")
        body = page.select_one("#cnblogs_post_body")
        heading = page.select_one("#cb_post_title_url")
        if body is None or heading is None:
            raise ContentUnavailableError("博客园文章正文不可访问")
        title = heading.get_text(strip=True)
        author_node = page.select_one("#post_detail .postDesc a")
        author = author_node.get_text(strip=True) if author_node else blog
        published = page.select_one("meta[property='article:published_time']")
        timestamp = None
        if published is not None and isinstance(value := published.get("content"), str):
            try:
                date = datetime.fromisoformat(value)
                if date.tzinfo is not None:
                    timestamp = int(date.timestamp())
            except ValueError:
                pass
        contents = article_contents(
            body,
            final_url,
            ("cnblogs.com", "cnblogsimg.com"),
            self.downloader,
            markdown=True,
            preserve_links=True,
            parse_special=partial(self._article_component, article_url=final_url),
        )
        if not contents:
            raise ContentUnavailableError("博客园文章正文为空")
        avatar = (
            await self._find_author_avatar(blog, final_url) if author_node else None
        )
        return Post(
            platform=self.platform,
            source_id=article_id,
            url=final_url,
            title=title,
            author=Author(
                author, avatar=avatar, profile_url=f"https://www.cnblogs.com/{blog}"
            ),
            timestamp=timestamp,
            contents=contents,
        )
