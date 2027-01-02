"""Implement the CNB WeChat QR login protocol."""

from __future__ import annotations

import json
import re
from contextlib import aclosing
from dataclasses import replace
from urllib.parse import urlsplit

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
from ...models import LoginEvent, LoginStatus
from ...utils.cookie import is_safe_cookie_value, parse_cookie_text


class CNBCredentialsRejected(PlatformLoginError):
    """Indicate that CNB explicitly rejected the supplied credentials."""


class _CNBLoginUnavailable(PlatformLoginError):
    """Indicate that CNB login cannot be reached temporarily."""


class CNBLoginProvider(QRLoginProvider):
    """Sign in to the CNB website through its WeChat QR flow."""

    name = "cnb"
    display_name = "CNB"
    ORIGIN = "https://cnb.cool"
    STATE_URL = f"{ORIGIN}/login/state"
    USER_URL = f"{ORIGIN}/user"
    BIND_COOKIE = "__Host-cnb_login_bind"
    QR_EXPIRES_IN_SECONDS = 600
    MAX_RESPONSE_BYTES = 64 * 1024
    MAX_QR_IMAGE_BYTES = 512 * 1024
    USER_AGENT = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/143.0.0.0 Safari/537.36"
    )
    _STATE_PATTERN = r"[A-Za-z0-9_-]{1,512}"
    _UUID_PATTERN = r"[A-Za-z0-9-]{1,128}"
    _BANNED_CODES = frozenset({10002})
    _CSRF_COOKIE_NAMES = frozenset({"csrfkey", "csrftoken"})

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
            headers={
                "Accept": "application/json",
                "User-Agent": self.USER_AGENT,
            },
        )

    async def create_qr_challenge(self) -> QRLoginChallenge:
        """Create a CNB WeChat QR challenge.

        CNB returns only ``state`` and ``uuid`` from ``/login/state``. The
        browser renders the QR image locally from
        ``https://cnb.cool/login/wx/jump?ticket={state}`` and keeps the
        ``__Host-cnb_login_bind`` cookie returned by the same response so the
        polling request remains bound to this ticket.

        Returns:
            The QR image, state/uuid session key, and lifetime.

        Raises:
            PlatformLoginError: CNB did not issue a usable QR challenge.
        """
        self._client.cookies.clear()
        try:
            status, payload = await self._get_json(self.STATE_URL)
        except _CNBLoginUnavailable as exc:
            raise PlatformLoginError(str(exc)) from exc
        if status != 200 or payload is None:
            raise PlatformLoginError("CNB 登录二维码获取失败。")
        state = payload.get("state")
        uuid = payload.get("uuid")
        if (
            not isinstance(state, str)
            or re.fullmatch(self._STATE_PATTERN, state) is None
        ):
            raise PlatformLoginError("CNB 登录二维码响应无效。")
        if (
            not isinstance(uuid, str)
            or re.fullmatch(self._UUID_PATTERN, uuid) is None
        ):
            raise PlatformLoginError("CNB 登录二维码响应无效。")
        if not self._has_binding_cookie():
            raise PlatformLoginError("CNB 登录会话初始化失败，请重试。")

        ticket_url = f"{self.ORIGIN}/login/wx/jump?ticket={state}"
        try:
            image_bytes = render_login_qr_png(ticket_url)
        except (OSError, ValueError) as exc:
            raise PlatformLoginError("CNB 登录二维码生成失败。") from exc
        if not 0 < len(image_bytes) <= self.MAX_QR_IMAGE_BYTES:
            raise PlatformLoginError("CNB 登录二维码过大。")
        return QRLoginChallenge(
            session_key=f"{state}:{uuid}",
            image_bytes=image_bytes,
            expires_in_seconds=self.QR_EXPIRES_IN_SECONDS,
        )

    async def poll_qr_status(self, session_key: str) -> LoginPollResult:
        """Poll the active CNB QR challenge.

        Args:
            session_key: State and uuid pair returned with create_qr_challenge().

        Returns:
            Current state and the website credential after confirmation.

        Raises:
            PlatformLoginError: CNB returned an invalid or rejected response.
        """
        state, separator, uuid = session_key.partition(":")
        if (
            not separator
            or re.fullmatch(self._STATE_PATTERN, state) is None
            or re.fullmatch(self._UUID_PATTERN, uuid) is None
        ):
            raise PlatformLoginError("CNB 登录会话无效。")

        url = f"{self.STATE_URL}/{state}"
        try:
            status, payload = await self._get_json(url, params={"uuid": uuid})
        except _CNBLoginUnavailable:
            return LoginPollResult(LoginPollState.WAITING)
        if status >= 500:
            # Poll again until the QR challenge deadline instead of ending login.
            return LoginPollResult(LoginPollState.WAITING)
        if payload is not None:
            code, message = self._error_fields(payload)
            if status == 400 and (
                code == 3 or "state is invalid" in message.lower()
            ):
                return LoginPollResult(LoginPollState.EXPIRED)
            if code in self._BANNED_CODES:
                raise PlatformLoginError("CNB 账号已被封禁，无法登录。")
            error = payload.get("error")
            if isinstance(error, dict) and error:
                raise PlatformLoginError(
                    message or "CNB 扫码登录失败，请重新获取二维码。"
                )
        if status != 200 or payload is None:
            _, message = self._error_fields(payload or {})
            raise PlatformLoginError(
                message or "CNB 扫码登录失败，请重新获取二维码。"
            )

        if payload.get("confirmed") is True:
            credential = self._credential_cookie_header()
            if not credential:
                raise PlatformLoginError(
                    "CNB 登录成功，但响应中缺少有效登录凭据。"
                )
            return LoginPollResult(LoginPollState.SUCCESS, credential)
        if payload.get("isExpired") is True:
            return LoginPollResult(LoginPollState.EXPIRED)
        nick_name = payload.get("nickName")
        avatar = payload.get("avatar")
        if (isinstance(nick_name, str) and nick_name.strip()) or (
            isinstance(avatar, str) and avatar.strip()
        ):
            return LoginPollResult(LoginPollState.SCANNED)
        return LoginPollResult(LoginPollState.WAITING)

    async def get_current_user(self, cookie_header: str) -> PlatformUser | None:
        """Look up the CNB account for a cookie header.

        Args:
            cookie_header: Cookie header value to validate.

        Returns:
            The signed-in account, or None when the response is inconclusive.

        Raises:
            CNBCredentialsRejected: CNB explicitly rejected the credential.
        """
        status, payload = await self._get_json(
            self.USER_URL, cookie_header=cookie_header
        )
        if status in {401, 403}:
            raise CNBCredentialsRejected("CNB 登录态已失效。")
        if status != 200 or payload is None:
            return None
        data = payload
        for key in ("result", "data", "user"):
            nested = payload.get(key)
            if isinstance(nested, dict):
                data = nested
                break
        username = self._text(data.get("username"))
        nickname = self._text(data.get("nickname") or data.get("nickName"))
        if not username and not nickname:
            return None
        return PlatformUser(
            user_id=username[:200],
            display_name=(nickname or username)[:200],
        )

    async def _get_json(
        self,
        url: str,
        *,
        params: dict[str, str] | None = None,
        cookie_header: str | None = None,
    ) -> tuple[int, dict | None]:
        headers = {
            "Accept": "application/json",
            "Referer": f"{self.ORIGIN}/",
            "User-Agent": self.USER_AGENT,
        }
        if cookie_header:
            headers["Cookie"] = cookie_header
        try:
            async with self._client.stream(
                "GET",
                url,
                headers=headers,
                params=params,
                follow_redirects=False,
            ) as response:
                status = response.status_code
                body = await read_login_response_body(
                    response,
                    limit=self.MAX_RESPONSE_BYTES,
                    platform=self.display_name,
                )
        except PlatformLoginError:
            raise
        except httpx.HTTPError as exc:
            raise _CNBLoginUnavailable(
                "CNB 登录服务请求失败，请稍后重试。"
            ) from exc
        try:
            decoded = json.loads(body)
        except (UnicodeDecodeError, json.JSONDecodeError):
            return status, None
        return status, decoded if isinstance(decoded, dict) else None

    def _has_binding_cookie(self) -> bool:
        return any(
            cookie.name == self.BIND_COOKIE
            and self._is_trusted_cookie_domain(cookie.domain)
            and not cookie.is_expired()
            for cookie in self._client.cookies.jar
        )

    def _credential_cookie_header(self) -> str:
        values: dict[str, str] = {}
        for cookie in self._client.cookies.jar:
            domain = str(cookie.domain or "")
            if not self._is_trusted_cookie_domain(domain):
                continue
            name = cookie.name
            value = cookie.value
            if (
                cookie.is_expired()
                or not isinstance(name, str)
                or not isinstance(value, str)
                or not is_safe_cookie_value(name)
                or not is_safe_cookie_value(value)
            ):
                continue
            values[name] = value
        # The ticket binding cookie is issued before confirmation and expires
        # with the QR challenge. Require at least one cookie set after the
        # WeChat approval before treating the login as complete.
        if not any(
            name != self.BIND_COOKIE and name not in self._CSRF_COOKIE_NAMES
            for name in values
        ):
            return ""
        return "; ".join(f"{name}={value}" for name, value in values.items())

    @staticmethod
    def _is_trusted_cookie_domain(domain: object) -> bool:
        host = str(domain or "").lower().lstrip(".")
        return host == "cnb.cool" or host.endswith(".cnb.cool")

    @staticmethod
    def _error_fields(payload: dict) -> tuple[int | None, str]:
        containers = [payload]
        error = payload.get("error")
        if isinstance(error, dict):
            containers.append(error)
        code: int | None = None
        for container in containers:
            raw = container.get("errcode")
            if raw is None:
                raw = container.get("code")
            if isinstance(raw, bool):
                continue
            try:
                code = int(raw)
            except (TypeError, ValueError):
                continue
            break
        message = ""
        for container in containers:
            for key in ("errmsg", "message", "msg"):
                value = container.get(key)
                if isinstance(value, str) and value.strip():
                    message = value.strip()[:200]
                    break
            if message:
                break
        return code, message

    @staticmethod
    def _text(value: object) -> str:
        if isinstance(value, bool) or not isinstance(value, (str, int)):
            return ""
        return str(value).strip()


class CNBLogin(QRLogin):
    """Keep CNB's credential check separate from the shared QR flow."""

    QR_READY_MESSAGE = "请使用手机微信 App 扫码验证"
    SCANNED_MESSAGE = "已扫码，请在手机微信 App 中确认"

    async def run(self):
        """Add CNB-specific WeChat wording to QR status events."""
        async for event in super().run():
            if event.status is LoginStatus.QR_READY:
                event = replace(event, message=self.QR_READY_MESSAGE)
            elif event.status is LoginStatus.SCANNED:
                event = replace(event, message=self.SCANNED_MESSAGE)
            yield event

    async def check(self, raw: str) -> bool | None:
        """Check CNB cookies without changing shared login behavior.

        Args:
            raw: Configured Cookie header or Netscape cookie text.

        Returns:
            True for a verified account, False for missing or explicitly
            rejected credentials, or None when the result is inconclusive.
        """
        header = self._validation_cookie_header(raw)
        if not header:
            return False
        try:
            async with aclosing(self._provider_type(self._config)) as provider:
                user = await provider.get_current_user(header)
        except CNBCredentialsRejected:
            return False
        except PlatformLoginError:
            return None
        except httpx.HTTPStatusError as exc:
            return False if exc.response.status_code in {401, 403} else None
        return True if user is not None else None

    @classmethod
    def _validation_cookie_header(cls, raw: str) -> str:
        parsed = urlsplit(CNBLoginProvider.USER_URL)
        host = (parsed.hostname or "").lower()
        path = parsed.path or "/"
        secure = parsed.scheme == "https"
        values: dict[str, tuple[int, str]] = {}
        for cookie in parse_cookie_text(raw, default_domain="cnb.cool"):
            if not cookie.match(host, path, secure):
                continue
            if not (
                is_safe_cookie_value(cookie.name)
                and is_safe_cookie_value(cookie.value)
            ):
                return ""
            current = values.get(cookie.name)
            if current is None or len(cookie.path) > current[0]:
                values[cookie.name] = (len(cookie.path), cookie.value)
        if not values:
            return ""
        return "; ".join(
            f"{name}={value}" for name, (_, value) in values.items()
        )
