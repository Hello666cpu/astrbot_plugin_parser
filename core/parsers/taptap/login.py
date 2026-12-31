"""Implement the TapTap website QR login protocol."""

from __future__ import annotations

import asyncio
import json
from contextlib import aclosing
from re import fullmatch
from urllib.parse import parse_qsl, urlencode, urlsplit
from uuid import uuid4

import httpx

from ...config import PluginConfig
from ...login.base import (
    LoginPollResult,
    LoginPollState,
    PlatformLoginError,
    PlatformUser,
    QRLoginChallenge,
    QRLoginProvider,
    read_login_response_body,
)
from ...login.qr import QRLogin, render_login_qr_png
from ...utils.cookie import is_safe_cookie_value, parse_cookie_config


class TapTapCredentialsRejected(PlatformLoginError):
    """Indicate that TapTap explicitly rejected the supplied credentials."""


class TapTapLoginProvider(QRLoginProvider):
    """Sign in to the TapTap website through its app QR flow."""

    name = "taptap"
    display_name = "TapTap"
    required_cookies = ("TAPTAP_SESSION",)

    ACCOUNTS_ORIGIN = "https://accounts.taptap.cn"
    WEB_ORIGIN = "https://www.taptap.cn"
    LOGIN_START_URL = f"{WEB_ORIGIN}/auth/login-by-accounts"
    DEVICE_CODE_GET_URL = f"{ACCOUNTS_ORIGIN}/api/device-code/get"
    DEVICE_CODE_LOGIN_URL = f"{ACCOUNTS_ORIGIN}/api/device-code/login"
    OAUTH_AUTH_URL = f"{ACCOUNTS_ORIGIN}/api/oauth2/auth/v2"
    OAUTH_APPROVE_URL = f"{ACCOUNTS_ORIGIN}/api/oauth2/approve/v2"
    CALLBACK_URL = f"{WEB_ORIGIN}/auth/callback-for-accounts"
    CURRENT_USER_URL = f"{WEB_ORIGIN}/webapiv2/account-profile/v1/me"
    CLIENT_ID = "wlL4e6uQdCa4nY69QS"
    WEB_SCOPE = "public_profile"
    QR_EXPIRES_IN_SECONDS = 300
    MAX_RESPONSE_BYTES = 64 * 1024
    MAX_QR_URL_LENGTH = 2048
    DEFAULT_POLL_INTERVAL_SECONDS = 5.0
    SLOW_DOWN_STEP_SECONDS = 5.0
    MAX_POLL_INTERVAL_SECONDS = 30.0
    TRANSIENT_BACKOFF_SECONDS = 2.0
    MAX_TRANSIENT_BACKOFF_SECONDS = 10.0
    USER_AGENT = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/143.0.0.0 Safari/537.36"
    )
    _SESSION_ID_PATTERN = (
        r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
        r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
    )
    _DEVICE_CODE_PATTERN = r"[A-Za-z0-9_-]{1,512}"
    _IGNORED_COOKIE_NAMES = frozenset(
        {
            "acw_tc",
            "aliyungf_tc",
            "t_trace",
            "tfstk",
            "web_app_uuid",
        }
    )
    _EXPIRED_ERRORS = frozenset(
        {
            "access_denied",
            "invalid_device_code",
            "invalid_grant",
            "invalid_grant_code",
            "expired_token",
        }
    )
    _AUTH_REJECTED_ERRORS = frozenset(
        {"access_denied", "unauthenticated", "unauthorized"}
    )
    _WAITING_ERRORS = frozenset({"authorization_pending", "slow_down"})

    def __init__(
        self,
        config: PluginConfig,
        *,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        super().__init__(
            config,
            client=client,
            follow_redirects=False,
            headers={"User-Agent": self.USER_AGENT},
        )
        self._uid = str(uuid4())
        self._accounts_xua = (
            "V=1&PN=Accounts&LANG=zh_CN&VN_CODE=10&LOC=CN&PLT=PC"
            f"&DS=Android&UID={self._uid}&OS=Windows&OSV=10&DT=PC"
        )
        self._web_xua = (
            "V=1&PN=WebApp&LANG=zh_CN&VN_CODE=93&VN=0.1.0&LOC=CN&PLT=PC"
        )
        self._poll_interval = self.DEFAULT_POLL_INTERVAL_SECONDS
        self._next_poll_at = 0.0
        self._server_error_backoff = 0.0

    async def create_qr_challenge(self) -> QRLoginChallenge:
        """Create a TapTap device-code QR challenge.

        Returns:
            The QR image, composite session key, and validity period.
        """
        self._client.cookies.clear()
        self._poll_interval = self.DEFAULT_POLL_INTERVAL_SECONDS
        self._next_poll_at = 0.0
        self._server_error_backoff = 0.0
        session_id = str(uuid4())
        url = f"{self.DEVICE_CODE_GET_URL}?{urlencode({'X-UA': self._accounts_xua})}"
        response, payload = await self._request_json(
            "POST",
            url,
            headers=self._accounts_headers(origin=True),
            data={"session_id": session_id, "session_type": "taptap"},
        )
        if response.status_code != 200 or payload.get("success") is not True:
            raise PlatformLoginError("TapTap 登录二维码获取失败。")
        data = payload.get("data")
        if not isinstance(data, dict):
            raise PlatformLoginError("TapTap 登录二维码响应无效。")
        device_code = data.get("device_code")
        qrcode_url = data.get("qrcode_url")
        if not isinstance(device_code, str) or not fullmatch(
            self._DEVICE_CODE_PATTERN, device_code
        ):
            raise PlatformLoginError("TapTap 登录二维码响应无效。")
        if not self._is_trusted_qr_url(qrcode_url):
            raise PlatformLoginError("TapTap 登录返回了无效的二维码地址。")
        if not isinstance(qrcode_url, str):
            raise PlatformLoginError("TapTap 登录返回了无效的二维码地址。")
        expires_in = self._positive_int(
            data.get("expires_in"), self.QR_EXPIRES_IN_SECONDS, maximum=600
        )
        self._poll_interval = float(
            self._positive_int(
                data.get("interval"),
                int(self.DEFAULT_POLL_INTERVAL_SECONDS),
                maximum=int(self.MAX_POLL_INTERVAL_SECONDS),
            )
        )
        try:
            image_bytes = render_login_qr_png(qrcode_url)
        except (OSError, ValueError) as exc:
            raise PlatformLoginError("TapTap 登录二维码生成失败。") from exc
        return QRLoginChallenge(
            session_key=f"{session_id}:{device_code}",
            image_bytes=image_bytes,
            expires_in_seconds=expires_in,
        )

    async def poll_qr_status(self, session_key: str) -> LoginPollResult:
        """Poll a TapTap device-code challenge.

        Args:
            session_key: Composite session id and device code from the challenge.

        Returns:
            Current login state and the website credential after confirmation.
        """
        session_id, device_code = self._parse_session_key(session_key)
        await self._wait_for_poll_slot()
        url = (
            f"{self.DEVICE_CODE_LOGIN_URL}?"
            f"{urlencode({'X-UA': self._accounts_xua})}"
        )
        response, payload = await self._request_json(
            "POST",
            url,
            headers=self._accounts_headers(origin=True),
            data={
                "device_code": device_code,
                "session_id": session_id,
                "session_type": "taptap",
            },
        )
        if response.status_code >= 500:
            self._schedule_poll_delay(self._next_transient_backoff())
            return LoginPollResult(LoginPollState.WAITING)
        self._server_error_backoff = 0.0
        data = payload.get("data")
        error = (
            str(data.get("error") or "")
            if isinstance(data, dict)
            else str(payload.get("error") or "")
        )
        if response.status_code == 200 and payload.get("success") is True:
            cookie_header = await self._complete_site_login()
            if not cookie_header:
                raise PlatformLoginError("TapTap 网页登录态换取失败。")
            return LoginPollResult(LoginPollState.SUCCESS, cookie_header)
        if error == "authorization_waiting":
            return LoginPollResult(LoginPollState.SCANNED)
        if error == "slow_down":
            self._honor_slow_down(data)
            return LoginPollResult(LoginPollState.WAITING)
        if error in self._WAITING_ERRORS:
            return LoginPollResult(LoginPollState.WAITING)
        if error in self._EXPIRED_ERRORS:
            return LoginPollResult(LoginPollState.EXPIRED)
        raise PlatformLoginError("TapTap 扫码登录失败，请重新获取二维码。")

    async def get_current_user(self, cookie_header: str) -> PlatformUser | None:
        """Look up the TapTap account associated with a website Cookie header.

        Args:
            cookie_header: Cookie header value for the website account request.

        Returns:
            The verified TapTap user, or None when the response is inconclusive.

        Raises:
            TapTapCredentialsRejected: TapTap explicitly rejected the credentials.
            httpx.HTTPStatusError: TapTap returned a non-401 HTTP error.
        """
        url = f"{self.CURRENT_USER_URL}?{urlencode({'X-UA': self._web_xua})}"
        headers = {
            "User-Agent": self.USER_AGENT,
            "Accept": "application/json, text/plain, */*",
            "Referer": f"{self.WEB_ORIGIN}/",
            "x-requested-with": "XMLHttpRequest",
            "Cookie": cookie_header,
        }
        response = await self._client.get(url, headers=headers)
        try:
            decoded = json.loads(response.content)
        except (UnicodeDecodeError, json.JSONDecodeError):
            decoded = None
        payload = decoded if isinstance(decoded, dict) else None
        error = self._payload_error(payload) if payload is not None else ""
        if response.status_code == 401 or error in self._AUTH_REJECTED_ERRORS:
            raise TapTapCredentialsRejected("TapTap 登录态已失效。")
        if response.status_code >= 400:
            response.raise_for_status()
        if payload is None:
            return None
        if payload.get("success") is False or error:
            return None
        data = payload.get("data")
        if not isinstance(data, dict):
            return None
        return self._parse_user(data)

    async def _complete_site_login(self) -> str:
        """Exchange the accounts session for website cookies.

        The website first creates a browser-bound login session and redirects
        to the accounts authorize page. Reusing that redirect's session id,
        state, and website cookie is required for the callback to accept the
        authorization code.

        Returns:
            Serialized website cookies, or an empty string when none were issued.
        """
        login_session_id = str(uuid4())
        start_headers = {
            "User-Agent": self.USER_AGENT,
            "Accept": "text/html,application/xhtml+xml",
            "Referer": f"{self.WEB_ORIGIN}/",
        }
        start = await self._client.get(
            self.LOGIN_START_URL,
            params={
                "session_id": login_session_id,
                "session_type": "taptap",
                "show_type": "full",
            },
            headers=start_headers,
        )
        if start.status_code not in {301, 302, 303, 307, 308}:
            raise PlatformLoginError(
                f"TapTap 网页登录初始化失败（HTTP {start.status_code}）。"
            )
        anonymous_session = self._site_cookie_value("TAPTAP_SESSION")
        oauth_params = self._parse_authorize_url(start.headers.get("location"))
        state = oauth_params["state"]
        original_query = urlencode(oauth_params)
        auth_headers = self._accounts_headers(
            referer=f"/authorize?{original_query}", origin=False
        )
        query = {**oauth_params, "parameters": original_query}
        query["X-UA"] = self._accounts_xua
        response, payload = await self._request_json(
            "GET",
            self.OAUTH_AUTH_URL,
            headers=auth_headers,
            params=query,
        )
        if response.status_code != 200 or payload.get("success") is not True:
            raise PlatformLoginError("TapTap 网页授权失败，请重新扫码。")
        data = payload.get("data")
        if not isinstance(data, dict):
            raise PlatformLoginError("TapTap 网页授权响应无效。")
        redirect_uri = data.get("redirect_uri")
        if not isinstance(redirect_uri, str) or not redirect_uri:
            redirect_uri = await self._approve_oauth(
                data,
                original_query,
                session_id=oauth_params["session_id"],
            )
        redirect_uri = self._validate_callback_url(redirect_uri, state)
        callback_headers = {
            "User-Agent": self.USER_AGENT,
            "Accept": "text/html,application/xhtml+xml",
            "Referer": f"{self.ACCOUNTS_ORIGIN}/authorize?{original_query}",
        }
        callback = await self._client.get(redirect_uri, headers=callback_headers)
        if callback.status_code not in {200, 301, 302, 303, 307, 308}:
            raise PlatformLoginError(
                f"TapTap 网页登录回调失败（HTTP {callback.status_code}）。"
            )
        return self._site_cookie_header(anonymous_session=anonymous_session)

    async def _approve_oauth(
        self,
        data: dict,
        original_query: str,
        *,
        session_id: str,
    ) -> str:
        """Approve the first-party OAuth request when consent is required.

        Args:
            data: Initial authorization response data.
            original_query: Original authorize query string.
            session_id: Browser-bound website login session id.

        Returns:
            The callback URL containing the authorization code.
        """
        grant_type = data.get("grant_type")
        continuation_code = data.get("continuation_code")
        client = data.get("client")
        client_id = client.get("id") if isinstance(client, dict) else None
        if not grant_type or not continuation_code:
            raise PlatformLoginError("TapTap 网页授权未返回跳转地址。")
        if not client_id:
            client_id = self.CLIENT_ID
        scopes = self._approve_scopes(data)
        url = f"{self.OAUTH_APPROVE_URL}?{urlencode({'X-UA': self._accounts_xua})}"
        headers = self._accounts_headers(
            referer=f"/authorize?{original_query}", origin=True
        )
        response, payload = await self._request_json(
            "POST",
            url,
            headers=headers,
            data={
                "grant_type": str(grant_type),
                "client_id": str(client_id),
                "continuation_code": str(continuation_code),
                "parameters": original_query,
                "session_id": session_id,
                "session_type": "taptap",
                "scopes": scopes,
            },
        )
        if response.status_code != 200 or payload.get("success") is not True:
            raise PlatformLoginError("TapTap 网页授权确认失败。")
        result = payload.get("data")
        redirect_uri = result.get("redirect_uri") if isinstance(result, dict) else None
        if not isinstance(redirect_uri, str) or not redirect_uri:
            raise PlatformLoginError("TapTap 网页授权确认后未返回跳转地址。")
        return redirect_uri

    async def _request_json(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str],
        **kwargs,
    ) -> tuple[httpx.Response, dict]:
        response = await self._client.request(method, url, headers=headers, **kwargs)
        if response.status_code >= 500:
            return response, {}
        try:
            raw = await read_login_response_body(
                response, limit=self.MAX_RESPONSE_BYTES, platform="TapTap"
            )
            payload = json.loads(raw)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise PlatformLoginError("TapTap 登录服务返回了无效响应。") from exc
        if not isinstance(payload, dict):
            raise PlatformLoginError("TapTap 登录服务返回了无效响应。")
        return response, payload

    def _accounts_headers(
        self,
        *,
        referer: str = "/login",
        origin: bool,
    ) -> dict[str, str]:
        headers = {
            "User-Agent": self.USER_AGENT,
            "Accept": "application/json, text/plain, */*",
            "Content-Type": "application/x-www-form-urlencoded",
            "Referer": f"{self.ACCOUNTS_ORIGIN}{referer}",
            "X-UA": self._accounts_xua,
        }
        if origin:
            headers["Origin"] = self.ACCOUNTS_ORIGIN
        return headers

    def _parse_session_key(self, session_key: str) -> tuple[str, str]:
        session_id, separator, device_code = session_key.partition(":")
        if (
            not separator
            or not fullmatch(self._SESSION_ID_PATTERN, session_id)
            or not fullmatch(self._DEVICE_CODE_PATTERN, device_code)
        ):
            raise PlatformLoginError("TapTap 登录会话无效，请重新获取二维码。")
        return session_id, device_code

    async def _sleep(self, delay: float) -> None:
        await asyncio.sleep(delay)

    async def _wait_for_poll_slot(self) -> None:
        loop = asyncio.get_running_loop()
        delay = self._next_poll_at - loop.time()
        self._next_poll_at = 0.0
        if delay > 0:
            await self._sleep(delay)

    def _schedule_poll_delay(self, delay: float) -> None:
        loop = asyncio.get_running_loop()
        self._next_poll_at = max(self._next_poll_at, loop.time() + delay)

    def _honor_slow_down(self, data: object) -> None:
        interval = 0
        if isinstance(data, dict):
            interval = self._positive_int(
                data.get("interval"), 0, maximum=int(self.MAX_POLL_INTERVAL_SECONDS)
            )
        if interval:
            self._poll_interval = max(self._poll_interval, float(interval))
        else:
            self._poll_interval = min(
                self.MAX_POLL_INTERVAL_SECONDS,
                self._poll_interval + self.SLOW_DOWN_STEP_SECONDS,
            )
        self._schedule_poll_delay(self._poll_interval)

    def _next_transient_backoff(self) -> float:
        self._server_error_backoff = min(
            self.MAX_TRANSIENT_BACKOFF_SECONDS,
            max(
                self.TRANSIENT_BACKOFF_SECONDS,
                self._server_error_backoff * 2,
            ),
        )
        return self._server_error_backoff

    def _site_cookie_value(self, name: str) -> str:
        for cookie in self._client.cookies.jar:
            if cookie.name != name or cookie.is_expired():
                continue
            if not self._domain_applies_to_site(cookie.domain):
                continue
            if not self._path_applies_to_site(cookie.path):
                continue
            value = cookie.value
            if isinstance(value, str) and is_safe_cookie_value(value):
                return value
        return ""

    def _site_cookie_header(self, *, anonymous_session: str = "") -> str:
        values: dict[str, str] = {}
        for cookie in self._client.cookies.jar:
            if cookie.name in self._IGNORED_COOKIE_NAMES or cookie.is_expired():
                continue
            if not self._domain_applies_to_site(cookie.domain):
                continue
            if not self._path_applies_to_site(cookie.path):
                continue
            value = cookie.value
            if isinstance(value, str) and is_safe_cookie_value(value):
                values[cookie.name] = value
        if any(name not in values for name in self.required_cookies):
            return ""
        if anonymous_session and values.get("TAPTAP_SESSION") == anonymous_session:
            return ""
        return "; ".join(f"{name}={value}" for name, value in values.items())

    @staticmethod
    def _domain_applies_to_site(domain: str) -> bool:
        return domain.lower() in {
            "taptap.cn",
            ".taptap.cn",
            ".www.taptap.cn",
            "www.taptap.cn",
        }

    @staticmethod
    def _path_applies_to_site(path: str) -> bool:
        return path in {"", "/"} or path.rstrip("/") == "/webapiv2"

    @classmethod
    def _is_trusted_qr_url(cls, url: object) -> bool:
        if not isinstance(url, str) or len(url) > cls.MAX_QR_URL_LENGTH:
            return False
        try:
            parsed = urlsplit(url)
            port = parsed.port
        except ValueError:
            return False
        return (
            parsed.scheme == "https"
            and port in {None, 443}
            and parsed.username is None
            and parsed.password is None
            and not parsed.fragment
            and (parsed.hostname or "").lower() == "accounts.taptap.cn"
            and parsed.path == "/device"
            and bool(parsed.query)
        )

    @classmethod
    def _parse_authorize_url(cls, url: object) -> dict[str, str]:
        if not isinstance(url, str) or not url or len(url) > 2048:
            raise PlatformLoginError("TapTap 网页登录跳转地址无效。")
        try:
            parsed = urlsplit(url)
            port = parsed.port
        except ValueError as exc:
            raise PlatformLoginError("TapTap 网页登录跳转地址无效。") from exc
        params = dict(parse_qsl(parsed.query, keep_blank_values=True))
        state = params.get("state", "")
        session_id = params.get("session_id", "")
        if (
            parsed.scheme != "https"
            or port not in {None, 443}
            or parsed.username is not None
            or parsed.password is not None
            or parsed.fragment
            or (parsed.hostname or "").lower() != "accounts.taptap.cn"
            or parsed.path != "/authorize"
            or params.get("client_id") != cls.CLIENT_ID
            or params.get("redirect_uri") != cls.CALLBACK_URL
            or params.get("response_type") != "code"
            or params.get("session_type") != "taptap"
            or not fullmatch(cls._SESSION_ID_PATTERN, session_id)
            or not fullmatch(r"[A-Za-z0-9_-]{1,64}", state)
        ):
            raise PlatformLoginError("TapTap 网页登录跳转地址无效。")
        return params

    @classmethod
    def _validate_callback_url(cls, url: str, state: str) -> str:
        try:
            parsed = urlsplit(url)
            port = parsed.port
        except ValueError as exc:
            raise PlatformLoginError("TapTap 网页授权返回了无效跳转地址。") from exc
        params = dict(parse_qsl(parsed.query))
        code = params.get("code", "")
        if (
            parsed.scheme != "https"
            or port not in {None, 443}
            or parsed.username is not None
            or parsed.password is not None
            or parsed.fragment
            or (parsed.hostname or "").lower() != "www.taptap.cn"
            or parsed.path != "/auth/callback-for-accounts"
            or params.get("state") != state
            or not code
            or len(code) > 2048
            or not is_safe_cookie_value(code)
        ):
            raise PlatformLoginError("TapTap 网页授权返回了无效跳转地址。")
        return url

    @staticmethod
    def _approve_scopes(data: dict) -> str:
        raw_scopes = data.get("scopes")
        scopes: list[str] = []
        if isinstance(raw_scopes, list):
            for item in raw_scopes:
                if isinstance(item, dict):
                    if item.get("allowed") is False:
                        continue
                    scope = item.get("scope")
                elif isinstance(item, str):
                    scope = item
                else:
                    continue
                if (
                    isinstance(scope, str)
                    and scope
                    and is_safe_cookie_value(scope)
                    and scope not in scopes
                ):
                    scopes.append(scope)
        return " ".join(scopes) or TapTapLoginProvider.WEB_SCOPE

    @classmethod
    def _parse_user(cls, data: dict) -> PlatformUser | None:
        profile = data
        for key in ("user", "profile", "account"):
            nested = data.get(key)
            if isinstance(nested, dict):
                profile = nested
                break
        user_id = ""
        for key in ("user_id", "id_str", "id", "uid"):
            value = profile.get(key)
            if isinstance(value, bool) or not isinstance(value, (str, int)):
                continue
            text = str(value).strip()
            if text:
                user_id = text
                break
        display_name = ""
        for key in ("name", "nickname", "display_name", "username"):
            value = profile.get(key)
            if isinstance(value, str) and value.strip():
                display_name = value.strip()[:200]
                break
        if not user_id and not display_name:
            return None
        return PlatformUser(user_id=user_id, display_name=display_name)

    @staticmethod
    def _payload_error(payload: dict) -> str:
        containers = (payload, payload.get("data"))
        for container in containers:
            if not isinstance(container, dict):
                continue
            for key in ("error", "error_code"):
                value = container.get(key)
                if isinstance(value, str) and value:
                    return value
        return ""

    @staticmethod
    def _positive_int(value: object, default: int, *, maximum: int) -> int:
        if isinstance(value, bool):
            return default
        try:
            number = int(value)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return default
        if number <= 0:
            return default
        return min(number, maximum)


class TapTapLogin(QRLogin):
    """Keep TapTap's credential check separate from the shared QR flow."""

    async def check(self, raw: str) -> bool | None:
        """Check TapTap cookies without changing the shared QR login behavior.

        Args:
            raw: Configured Cookie header or Netscape cookie text.

        Returns:
            True for a verified account, False for missing or explicitly
            rejected credentials, or None when the result is inconclusive.
        """
        required_cookies = self._provider_type.required_cookies
        cookies = dict(parse_cookie_config(raw))
        if (
            not cookies
            or any(name not in cookies for name in required_cookies)
            or not all(is_safe_cookie_value(value) for value in cookies.values())
        ):
            return False
        header = "; ".join(f"{name}={value}" for name, value in cookies.items())
        try:
            async with aclosing(self._provider_type(self._config)) as provider:
                user = await provider.get_current_user(header)
        except TapTapCredentialsRejected:
            return False
        except httpx.HTTPStatusError as exc:
            return False if exc.response.status_code == 401 else None
        return True if user is not None else None
