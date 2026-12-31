"""Complete Zhihu anti-crawl verification inside the plugin page."""

import asyncio
import json
import secrets
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx

from astrbot.api import logger

from ...login.base import PlatformLoginError, read_login_response_body
from .signature import build_zse_headers


class ZhihuVerification:
    """Hold one Zhihu anti-crawl verification session.

    The provider keeps its own ``httpx`` client alive while the shared QR login
    runner waits on ``wait()``.  The web layer exposes only ``public_payload()``
    to the plugin page and calls ``submit()`` with the captcha ticket returned by
    Zhihu's own captcha widget.
    """

    APP_ID = "lsxNQs26Wva2"
    CAPTCHA_API_URL = "https://captcha.zhihu.com/api/v1/captcha"
    APPEAL_URL = "https://www.zhihu.com/api/v4/anticrawl/new_captcha_appeal"
    UNHUMAN_PATH = "/account/unhuman"
    TIMEOUT_SECONDS = 300
    MAX_RESPONSE_BYTES = 64 * 1024
    HARD_BLOCK_TYPES = frozenset(
        {
            "abuseip",
            "imfrozen",
            "R7Y4A9",
            "V9N5K7",
            "F3G8B2",
            "T2Y5H9",
            "J6P8S3",
            "U4E3Z1",
            "B8F2T6",
            "L7K9D5",
            "G3C6M2",
            "R2T6S9",
        }
    )
    HARD_BLOCK_MESSAGES = {
        "imfrozen": "知乎提示当前账号被限制，请通过官方渠道申诉后再试。",
        "R7Y4A9": "知乎提示该账号因异常行为被暂时限制使用，请稍后重试。",
        "V9N5K7": "知乎提示当前网络环境异常，已被暂时限制使用，请更换网络后重试。",
        "F3G8B2": "知乎提示当前出口 IP 存在异常，已被暂时限制使用，请更换网络后重试。",
        "T2Y5H9": "知乎提示请求参数异常，请升级客户端或稍后重试。",
        "J6P8S3": "知乎提示账号存在异常访问行为，会员内容访问权限被暂停。",
        "U4E3Z1": "知乎要求登录后再继续访问，请完成扫码登录。",
        "B8F2T6": "知乎提示账号操作频率过快，请稍后重试。",
        "L7K9D5": "知乎提示当前 IP 操作频率过快，请稍后重试。",
        "G3C6M2": "知乎提示当前请求存在异常，本次访问被暂时限制。",
        "R2T6S9": "知乎提示当前请求存在异常，本次访问被暂时限制。",
    }
    SCRIPT_HOSTS = frozenset({"cstaticdun.126.net", "captcha.zhihu.com"})

    def __init__(self, provider, redirect_url: str) -> None:
        self._provider = provider
        self.id = secrets.token_urlsafe(18)
        self._unhuman_url = redirect_url
        self._session = self._parse_session(redirect_url)
        self._loop = asyncio.get_running_loop()
        self._future = self._loop.create_future()
        self._lock = asyncio.Lock()
        self.scripts: list[str] = []
        self._captcha_session_id = ""
        self.available = False
        self.error = ""
        self._already_verified = False

    @classmethod
    def from_redirect(cls, provider, redirect_url: str) -> "ZhihuVerification | None":
        """Create a verification session only for a trusted unhuman URL."""
        if not redirect_url or not provider._is_trusted_https_url(redirect_url):
            return None
        parts = urlsplit(redirect_url)
        if parts.path.rstrip("/") != cls.UNHUMAN_PATH:
            return None
        if not cls._session_from_url(redirect_url):
            return None
        return cls(provider, redirect_url)

    @classmethod
    def _session_from_url(cls, url: str) -> str:
        try:
            values = parse_qs(urlsplit(url).query).get("session", [])
        except ValueError:
            return ""
        session = values[0] if values else ""
        if not session or len(session) > 256:
            return ""
        if not all(ch.isalnum() or ch in "_-" for ch in session):
            return ""
        return session

    @staticmethod
    def _parse_session(url: str) -> str:
        return ZhihuVerification._session_from_url(url)

    def _fail(self, message: str) -> None:
        self.error = message
        self.available = False

    def _reset_provider_session(self) -> None:
        reset = getattr(self._provider, "reset_anonymous_session", None)
        if callable(reset):
            reset()

    async def prepare(self) -> None:
        """Check the block reason and fetch Zhihu's captcha widget scripts."""
        try:
            status = await self._get_appeal_status()
            if self._is_unblocked(status):
                self._already_verified = True
                self.available = True
                self._reset_provider_session()
                return
            if self._is_hard_block(status):
                self._fail(self._hard_block_message(status))
                return
            scripts = await self._create_captcha()
            self.scripts = scripts
            self.available = True
        except PlatformLoginError as exc:
            self._fail(str(exc))
        except (httpx.HTTPError, ValueError, OSError) as exc:
            logger.warning("Zhihu verification setup failed (%s)", type(exc).__name__)
            self._fail("知乎安全验证加载失败，请稍后重试。")

    async def wait(self) -> None:
        """Wait until the plugin page submits a valid captcha result."""
        if self._already_verified or self._future.done():
            return
        if not self.available:
            raise PlatformLoginError(self.error or "知乎安全验证不可用，请稍后重试。")
        try:
            await asyncio.wait_for(self._future, timeout=self.TIMEOUT_SECONDS)
        except TimeoutError as exc:
            raise PlatformLoginError("知乎安全验证超时，请重新发起登录。") from exc

    async def submit(self, result: str) -> dict:
        """Validate one captcha result and resume the waiting QR login."""
        if not self.available:
            return {"success": False, "message": self.error or "知乎安全验证已失效，请重新登录。"}
        if self._future.done():
            return {"success": False, "message": "知乎安全验证已完成。"}
        cleaned = result.strip() if isinstance(result, str) else ""
        if not cleaned or len(cleaned) > 4096 or not cleaned.isprintable():
            return {"success": False, "message": "验证结果无效，请重试。"}
        async with self._lock:
            if self._future.done():
                return {"success": False, "message": "知乎安全验证已完成。"}
            captcha_accepted = False
            try:
                verified = await self._verify_ticket(cleaned)
                if not verified:
                    return {"success": False, "message": "验证未通过，请重试。"}
                captcha_accepted = True
            except PlatformLoginError as exc:
                return {"success": False, "message": str(exc)}
            except (httpx.HTTPError, ValueError, OSError) as exc:
                logger.warning("Zhihu verification submit failed (%s)", type(exc).__name__)
                return {"success": False, "message": "知乎安全验证请求失败，请稍后重试。"}
            # Zhihu's own page closes the captcha popup as soon as captcha.zhihu.com
            # accepts the ticket, then posts the appeal and polls its status.
            # Mirror that: a ticket accepted by the captcha service must close the
            # widget even if the follow-up appeal is rejected.
            appeal_payload: dict = {}
            appeal_error = ""
            try:
                appeal_payload = await self._post_appeal()
            except PlatformLoginError as exc:
                appeal_error = str(exc)
            except (httpx.HTTPError, ValueError, OSError) as exc:
                logger.warning("Zhihu verification appeal failed (%s)", type(exc).__name__)
                appeal_error = "知乎安全验证请求失败，请稍后重试。"
            try:
                status = await self._get_appeal_status()
            except PlatformLoginError as exc:
                status = {}
                appeal_error = appeal_error or str(exc)
            except (httpx.HTTPError, ValueError, OSError) as exc:
                logger.warning("Zhihu verification status failed (%s)", type(exc).__name__)
                status = {}
                appeal_error = appeal_error or "知乎安全验证请求失败，请稍后重试。"
            if not (self._is_unblocked(appeal_payload) or self._is_unblocked(status)):
                logger.warning(
                    "Zhihu verification still blocked (post_code=%s, post_error=%s, "
                    "block_level=%s, block_type=%s)",
                    appeal_payload.get("code"),
                    appeal_payload.get("error"),
                    self._field(status, "block_level", "blockLevel"),
                    self._block_type(status) or "unknown",
                )
                message = (
                    self._response_message(appeal_payload)
                    or appeal_error
                    or self._hard_block_message(status)
                    or "平台仍要求完成验证，请重试。"
                )
                return {
                    "success": False,
                    "message": message,
                    "captcha_accepted": True,
                }
            self.available = False
            # A fresh anonymous session is required for the QR challenge
            # retried by QRLogin; cookies left from the captcha session cause
            # Zhihu to challenge the request again or reject the bootstrap.
            self._reset_provider_session()
            if not self._future.done():
                self._future.set_result(None)
            return {"success": True}

    def public_payload(self) -> dict:
        """Return the browser-safe part of this verification session."""
        payload = {
            "id": self.id,
            "kind": "zhihu_captcha",
            "provider": "zhihu",
            "available": self.available and not self._already_verified,
            "scripts": list(self.scripts) if self.available else [],
        }
        if self.error:
            payload["error"] = self.error
        return payload

    def cancel(self) -> None:
        """Cancel a pending verification when the login stream closes."""
        if not self._future.done():
            self._future.cancel()

    async def _get_appeal_status(self) -> dict:
        url = f"{self.APPEAL_URL}?{urlencode({'session': self._session})}"
        headers = {
            **self._provider._request_headers(url),
            "Referer": self._unhuman_url,
            "Accept": "application/json, text/plain, */*",
        }
        return await self._request_json("GET", url, headers=headers)

    async def _post_appeal(self) -> dict:
        headers = {
            **self._provider._request_headers(self.APPEAL_URL),
            "Content-Type": "application/json",
            "Referer": self._unhuman_url,
            "Origin": "https://www.zhihu.com",
            "Accept": "application/json, text/plain, */*",
        }
        return await self._request_json(
            "POST",
            self.APPEAL_URL,
            headers=headers,
            json_body={"session": self._session},
        )

    async def _create_captcha(self) -> list[str]:
        headers = self._captcha_headers()
        payload = await self._request_json(
            "POST",
            self.CAPTCHA_API_URL,
            headers=headers,
            json_body={"appId": self.APP_ID, "data": {}},
        )
        scripts = payload.get("script")
        if (
            not isinstance(scripts, list)
            or len(scripts) != 2
            or not all(self._valid_script_url(url) for url in scripts)
        ):
            raise PlatformLoginError("知乎安全验证配置无效，请稍后重试。")
        query = parse_qs(urlsplit(scripts[1]).query)
        session_ids = query.get("sessionId", [])
        session_id = session_ids[0] if session_ids else ""
        if not session_id or len(session_id) > 1024:
            raise PlatformLoginError("知乎安全验证会话无效，请稍后重试。")
        self._captcha_session_id = session_id
        return [str(url) for url in scripts]

    async def _verify_ticket(self, ticket: str) -> bool:
        headers = self._captcha_headers()
        headers["Content-Type"] = "application/json"
        payload = await self._request_json(
            "PUT",
            self.CAPTCHA_API_URL,
            headers=headers,
            json_body={
                "ticket": ticket,
                "appId": self.APP_ID,
                "sessionId": self._captcha_session_id,
            },
        )
        return payload.get("success") is True

    def _captcha_headers(self) -> dict[str, str]:
        d_c0 = self._provider._cookie_value("d_c0")
        headers = {
            "Accept": "application/json, text/plain, */*",
            "Origin": "https://www.zhihu.com",
            "Referer": self._unhuman_url,
        }
        if d_c0:
            headers.update(build_zse_headers("/api/v1/captcha", d_c0))
        return headers

    async def _request_json(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str],
        json_body: dict | None = None,
    ) -> dict:
        async with self._provider._client.stream(
            method,
            url,
            headers=headers,
            json=json_body,
            follow_redirects=False,
        ) as response:
            if response.is_redirect:
                raise PlatformLoginError("知乎安全验证返回了不安全的重定向。")
            content = await read_login_response_body(
                response,
                limit=self.MAX_RESPONSE_BYTES,
                platform=self._provider.display_name,
            )
            if response.status_code in {401, 403, 429} or response.status_code >= 400:
                raise PlatformLoginError("知乎安全验证请求被拒绝，请稍后重试。")
            payload = json.loads(content)
        if not isinstance(payload, dict):
            raise PlatformLoginError("知乎安全验证返回了无效响应。")
        return payload

    @classmethod
    def _valid_script_url(cls, value: object) -> bool:
        if not isinstance(value, str) or len(value) > 4096:
            return False
        try:
            parts = urlsplit(value)
        except ValueError:
            return False
        return (
            parts.scheme == "https"
            and parts.hostname in cls.SCRIPT_HOSTS
            and not parts.username
            and not parts.password
        )

    @staticmethod
    def _field(payload: dict, snake: str, camel: str):
        return payload.get(snake, payload.get(camel))

    @classmethod
    def _is_unblocked(cls, payload: dict) -> bool:
        block = cls._field(payload, "block_level", "blockLevel")
        code = payload.get("code")
        try:
            return block in {0, "0"} or code in {0, "0"}
        except TypeError:
            return False

    @classmethod
    def _block_type(cls, payload: dict) -> str:
        redirect = cls._field(payload, "redirect_url", "redirectUrl") or ""
        if not isinstance(redirect, str):
            return ""
        try:
            query = parse_qs(urlsplit(redirect).query)
        except ValueError:
            return ""
        return (query.get("type") or [""])[0]

    @classmethod
    def _is_hard_block(cls, payload: dict) -> bool:
        return cls._block_type(payload) in cls.HARD_BLOCK_TYPES

    @classmethod
    def _hard_block_message(cls, payload: dict) -> str:
        block_type = cls._block_type(payload)
        if block_type not in cls.HARD_BLOCK_TYPES:
            return ""
        if block_type == "abuseip":
            return (
                "知乎拒绝了当前网络出口 IP（abuseip），该限制无法通过验证码解除。"
                "请关闭代理或切换网络后重试，或联系知乎 antispam@zhihu.com。"
            )
        return cls.HARD_BLOCK_MESSAGES.get(
            block_type,
            "知乎提示当前网络或账号已被限制，请更换网络或联系知乎处理。",
        )

    @classmethod
    def _response_message(cls, payload: dict) -> str:
        error = payload.get("error")
        if isinstance(error, dict):
            message = error.get("message")
            if isinstance(message, str) and message.strip():
                return message.strip()
        message = payload.get("message")
        if isinstance(message, str) and message.strip():
            return message.strip()
        return ""
