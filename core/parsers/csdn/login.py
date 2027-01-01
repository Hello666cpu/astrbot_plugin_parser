"""Implement the CSDN WeChat and App QR login protocols."""

from __future__ import annotations

import base64
import binascii
import json
from collections.abc import Mapping
from contextlib import aclosing
from re import fullmatch
from typing import Any
from urllib.parse import unquote, urlsplit

import httpx

from ...config import PluginConfig
from ...login.base import (
    LoginPollResult,
    LoginPollState,
    PlatformLoginError,
    PlatformUser,
    PlatformVerificationRequired,
    QRLoginChallenge,
    QRLoginProvider,
    read_login_response_body,
)
from ...login.qr import QRLogin, render_login_qr_png
from ...utils.cookie import (
    is_safe_cookie_value,
    parse_cookie_header,
    parse_cookie_text,
)


class CSDNCredentialsRejected(PlatformLoginError):
    """Indicate that CSDN explicitly rejected the supplied credentials."""


class CSDNLoginProvider(QRLoginProvider):
    """Sign in to CSDN with either its WeChat or App QR flow."""

    name = "csdn"
    display_name = "CSDN"
    required_cookies = ("UserToken",)

    ORIGIN = "https://passport.csdn.net"
    LOGIN_URL = f"{ORIGIN}/login"
    WECHAT_CREATE_URL = f"{ORIGIN}/v1/register/pc/wxapplets/createQrCode"
    WECHAT_CHECK_SCAN_URL = f"{ORIGIN}/v1/register/pc/wxapplets/checkScan"
    WECHAT_DO_LOGIN_URL = f"{ORIGIN}/v1/register/pc/wxapplets/doLogin"
    APP_CREATE_URL = f"{ORIGIN}/v1/api/app/scan/createAppScan"
    APP_POLL_URL = f"{ORIGIN}/v1/api/app/scan/webRefreshToken"
    USER_STATUS_URL = f"{ORIGIN}/v1/api/check/userstatus"

    QR_EXPIRES_IN_SECONDS = 300
    MAX_RESPONSE_BYTES = 64 * 1024
    MAX_QR_RESPONSE_BYTES = 1024 * 1024
    MAX_QR_IMAGE_BYTES = 512 * 1024
    MODE_WECHAT = "wechat"
    MODE_APP = "app"
    USER_AGENT = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/143.0.0.0 Safari/537.36"
    )
    _SCENE_ID_PATTERN = r"[A-Za-z0-9_-]{1,256}"
    _APP_TOKEN_PATTERN = r"[A-Za-z0-9_-]{1,128}"
    _DATA_URL_PATTERN = r"data:image/(?:png|jpe?g|webp);base64,([A-Za-z0-9+/=]+)"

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
        self._mode = self._configured_mode(config)

    @classmethod
    def _configured_mode(cls, config: PluginConfig) -> str:
        item = getattr(config.parser, cls.name, None)
        raw_data = getattr(item, "raw_data", None)
        raw = raw_data() if callable(raw_data) else {}
        value = raw.get("login_type") if isinstance(raw, Mapping) else None
        if value is None and item is not None:
            value = getattr(item, "login_type", None)
        if str(value or "").strip().lower() == cls.MODE_APP:
            return cls.MODE_APP
        return cls.MODE_WECHAT

    async def create_qr_challenge(self) -> QRLoginChallenge:
        """Create a QR challenge for the configured CSDN login method.

        Returns:
            The QR image, mode-prefixed session key, and validity period.
        """
        self._client.cookies.clear()
        if self._mode == self.MODE_APP:
            return await self._create_app_challenge()
        return await self._create_wechat_challenge()

    async def _create_wechat_challenge(self) -> QRLoginChallenge:
        status, payload = await self._post_json(
            self.WECHAT_CREATE_URL, limit=self.MAX_QR_RESPONSE_BYTES
        )
        if status != 200 or payload is None:
            raise PlatformLoginError("CSDN 微信登录二维码获取失败。")
        if payload.get("status") is not True:
            raise PlatformLoginError(self._message(payload, "CSDN 微信登录二维码获取失败。"))
        data = payload.get("data")
        if not isinstance(data, dict):
            raise PlatformLoginError("CSDN 微信登录二维码响应无效。")
        scene_id = data.get("sceneId")
        if not isinstance(scene_id, str) or not fullmatch(
            self._SCENE_ID_PATTERN, scene_id
        ):
            raise PlatformLoginError("CSDN 微信登录二维码响应无效。")
        image_bytes = self._decode_qr_data_url(data.get("qrCodeUrl"))
        return QRLoginChallenge(
            session_key=f"{self.MODE_WECHAT}:{scene_id}",
            image_bytes=image_bytes,
            expires_in_seconds=self.QR_EXPIRES_IN_SECONDS,
        )

    async def _create_app_challenge(self) -> QRLoginChallenge:
        status, payload = await self._post_json(self.APP_CREATE_URL)
        if status != 200 or payload is None:
            raise PlatformLoginError("CSDN App 登录二维码获取失败。")
        if payload.get("status") is not True:
            raise PlatformLoginError(self._message(payload, "CSDN App 登录二维码获取失败。"))
        data = payload.get("data")
        if not isinstance(data, dict):
            raise PlatformLoginError("CSDN App 登录二维码响应无效。")
        token = data.get("token")
        if not isinstance(token, str) or not fullmatch(self._APP_TOKEN_PATTERN, token):
            raise PlatformLoginError("CSDN App 登录二维码响应无效。")
        qr_url = data.get("url")
        if not isinstance(qr_url, str) or not self._is_trusted_app_qr_url(
            qr_url, token
        ):
            raise PlatformLoginError("CSDN App 登录返回了无效的二维码地址。")
        try:
            image_bytes = render_login_qr_png(qr_url)
        except (OSError, ValueError) as exc:
            raise PlatformLoginError("CSDN App 登录二维码生成失败。") from exc
        if len(image_bytes) > self.MAX_QR_IMAGE_BYTES:
            raise PlatformLoginError("CSDN App 登录二维码过大。")
        return QRLoginChallenge(
            session_key=f"{self.MODE_APP}:{token}",
            image_bytes=image_bytes,
            expires_in_seconds=self.QR_EXPIRES_IN_SECONDS,
        )

    async def poll_qr_status(self, session_key: str) -> LoginPollResult:
        """Poll the active CSDN QR challenge.

        Args:
            session_key: Mode-prefixed challenge key from create_qr_challenge().

        Returns:
            Current login state and the website credential after confirmation.
        """
        mode, separator, credential = session_key.partition(":")
        if not separator or not credential:
            raise PlatformLoginError("CSDN 登录会话无效。")
        if mode == self.MODE_WECHAT:
            if not fullmatch(self._SCENE_ID_PATTERN, credential):
                raise PlatformLoginError("CSDN 登录会话无效。")
            return await self._poll_wechat(credential)
        if mode == self.MODE_APP:
            if not fullmatch(self._APP_TOKEN_PATTERN, credential):
                raise PlatformLoginError("CSDN 登录会话无效。")
            return await self._poll_app(credential)
        raise PlatformLoginError("CSDN 登录会话无效。")

    async def _poll_wechat(self, scene_id: str) -> LoginPollResult:
        status, payload = await self._post_json(
            self.WECHAT_CHECK_SCAN_URL, payload={"sceneId": scene_id}
        )
        if status >= 500:
            raise PlatformLoginError("CSDN 登录服务暂时不可用。")
        if status != 200 or payload is None:
            raise PlatformLoginError("CSDN 扫码登录失败，请重新获取二维码。")
        if payload.get("status") is not True:
            code = str(payload.get("code") or "")
            message = self._message(payload, "")
            if code == "1071" or "失效" in message or "过期" in message:
                return LoginPollResult(LoginPollState.EXPIRED)
            if code == "1070" or "未扫码" in message:
                return LoginPollResult(LoginPollState.WAITING)
            raise PlatformLoginError(message or "CSDN 扫码登录失败，请重新获取二维码。")
        return await self._complete_wechat_login(scene_id)

    async def _complete_wechat_login(self, scene_id: str) -> LoginPollResult:
        status, payload = await self._post_json(
            self.WECHAT_DO_LOGIN_URL, payload={"sceneId": scene_id}
        )
        if status >= 500:
            raise PlatformLoginError("CSDN 登录服务暂时不可用。")
        if status != 200 or payload is None:
            raise PlatformLoginError("CSDN 扫码登录失败，请重新获取二维码。")
        code = str(payload.get("code") or "")
        message = self._message(payload, "")
        if code == "1232":
            raise PlatformLoginError(message or "CSDN 账号今日登录受限，请稍后再试。")
        if code in {"1233", "1077"}:
            raise PlatformVerificationRequired(message or "CSDN 要求完成额外验证。")
        if payload.get("status") is True:
            data = payload.get("data")
            if not isinstance(data, dict) or not isinstance(
                data.get("redirectUrl"), str
            ):
                raise PlatformLoginError("CSDN 登录响应无效。")
            return self._success_result()
        if code == "1070":
            return LoginPollResult(LoginPollState.SCANNED)
        if code == "1071":
            return LoginPollResult(LoginPollState.EXPIRED)
        raise PlatformLoginError(message or "CSDN 扫码登录失败，请重新获取二维码。")

    async def _poll_app(self, token: str) -> LoginPollResult:
        status, payload = await self._post_json(
            self.APP_POLL_URL, payload={"token": token}
        )
        if status >= 500:
            raise PlatformLoginError("CSDN 登录服务暂时不可用。")
        if status != 200 or payload is None:
            raise PlatformLoginError("CSDN 扫码登录失败，请重新获取二维码。")
        message = self._message(payload, "")
        data = payload.get("data")
        result_code: int | None = None
        if isinstance(data, dict):
            raw_code = data.get("code")
            if not isinstance(raw_code, bool):
                try:
                    result_code = int(raw_code)  # type: ignore[arg-type]
                except (TypeError, ValueError):
                    result_code = None
        err_code = str(payload.get("err_code") or "")
        if not err_code and isinstance(data, dict):
            err_code = str(data.get("err_code") or "")
        if err_code == "1232":
            raise PlatformLoginError(message or "CSDN 账号登录受限，请稍后再试。")
        if err_code == "1233":
            raise PlatformVerificationRequired(message or "CSDN 要求完成额外验证。")
        if payload.get("status") is not True:
            raise PlatformLoginError(message or "CSDN 扫码登录失败，请重新获取二维码。")
        if result_code == 0:
            return LoginPollResult(LoginPollState.WAITING)
        if result_code == 1:
            return LoginPollResult(LoginPollState.SCANNED)
        if result_code == 4:
            return LoginPollResult(LoginPollState.EXPIRED)
        if result_code == 2:
            return self._success_result()
        raise PlatformLoginError(message or "CSDN 扫码登录失败，请重新获取二维码。")

    def _success_result(self) -> LoginPollResult:
        credential = self._credential_text()
        if not credential:
            raise PlatformLoginError("CSDN 登录态获取失败，请重新扫码。")
        return LoginPollResult(LoginPollState.SUCCESS, credential)

    async def get_current_user(self, cookie_header: str) -> PlatformUser | None:
        """Look up the CSDN account for a cookie header.

        Args:
            cookie_header: Cookie header value to validate.

        Returns:
            The signed-in account, or None when the response is inconclusive.

        Raises:
            CSDNCredentialsRejected: CSDN explicitly rejected the credential.
        """
        status, payload = await self._post_json(
            self.USER_STATUS_URL, cookie_header=cookie_header
        )
        if status in {401, 403}:
            raise CSDNCredentialsRejected("CSDN 登录态已失效。")
        if status != 200 or payload is None:
            return None
        if payload.get("status") is not True:
            if payload.get("status") is False:
                raise CSDNCredentialsRejected("CSDN 登录态已失效。")
            return None
        user = self._parse_user(payload.get("data"))
        if not user.user_id and not user.display_name:
            return self._cookie_user(cookie_header)
        return user

    async def _post_json(
        self,
        url: str,
        *,
        payload: dict[str, Any] | None = None,
        cookie_header: str | None = None,
        limit: int | None = None,
    ) -> tuple[int, dict[str, Any] | None]:
        headers = {
            "Accept": "application/json, text/plain, */*",
            "Referer": self.LOGIN_URL,
            "User-Agent": self.USER_AGENT,
            "X-Requested-With": "XMLHttpRequest",
        }
        if cookie_header:
            headers["Cookie"] = cookie_header
        async with self._client.stream(
            "POST", url, headers=headers, json=payload
        ) as response:
            status = response.status_code
            body = await read_login_response_body(
                response,
                limit=limit or self.MAX_RESPONSE_BYTES,
                platform="CSDN",
            )
        try:
            decoded = json.loads(body)
        except (UnicodeDecodeError, json.JSONDecodeError):
            return status, None
        return status, decoded if isinstance(decoded, dict) else None

    @classmethod
    def _decode_qr_data_url(cls, value: object) -> bytes:
        if not isinstance(value, str) or len(value) > cls.MAX_QR_RESPONSE_BYTES * 2:
            raise PlatformLoginError("CSDN 微信登录二维码响应无效。")
        match = fullmatch(cls._DATA_URL_PATTERN, value)
        if match is None:
            raise PlatformLoginError("CSDN 微信登录二维码响应无效。")
        try:
            image_bytes = base64.b64decode(match.group(1), validate=True)
        except (binascii.Error, ValueError) as exc:
            raise PlatformLoginError("CSDN 微信登录二维码响应无效。") from exc
        if not 0 < len(image_bytes) <= cls.MAX_QR_IMAGE_BYTES:
            raise PlatformLoginError("CSDN 微信登录二维码过大。")
        if not (
            image_bytes.startswith(b"\x89PNG\r\n\x1a\n")
            or image_bytes.startswith(b"\xff\xd8\xff")
            or (
                len(image_bytes) >= 12
                and image_bytes[:4] == b"RIFF"
                and image_bytes[8:12] == b"WEBP"
            )
        ):
            raise PlatformLoginError("CSDN 微信登录二维码响应无效。")
        return image_bytes

    @staticmethod
    def _is_trusted_app_qr_url(value: str, token: str) -> bool:
        parsed = urlsplit(value)
        return (
            parsed.scheme == "https"
            and parsed.hostname == "passport.csdn.net"
            and parsed.port is None
            and parsed.username is None
            and parsed.password is None
            and parsed.query == ""
            and parsed.fragment == ""
            and parsed.path == f"/v1/api/app/scan/login/{token}"
        )

    def _credential_text(self) -> str:
        lines: list[str] = []
        names: set[str] = set()
        for cookie in self._client.cookies.jar:
            domain = cookie.domain.lower()
            path = cookie.path or "/"
            name = cookie.name
            value = cookie.value
            if (
                cookie.is_expired()
                or not self._is_trusted_cookie_domain(domain)
                or not isinstance(name, str)
                or not isinstance(value, str)
                or not path.startswith("/")
                or any(
                    sep in name for sep in ("=", ";")
                )
                or any(char.isspace() for char in domain)
                or any(char.isspace() for char in path)
                or not is_safe_cookie_value(name)
                or not is_safe_cookie_value(value)
            ):
                continue
            include_subdomains = "TRUE" if domain.startswith(".") else "FALSE"
            secure = "TRUE" if cookie.secure else "FALSE"
            expires = int(cookie.expires) if cookie.expires else 0
            lines.append(
                "\t".join(
                    (
                        domain,
                        include_subdomains,
                        path,
                        secure,
                        str(expires),
                        name,
                        value,
                    )
                )
            )
            names.add(name)
        if any(name not in names for name in self.required_cookies):
            return ""
        return "\n".join(("# Netscape HTTP Cookie File", *lines))

    @staticmethod
    def _is_trusted_cookie_domain(domain: str) -> bool:
        host = domain.lower().lstrip(".")
        return host == "csdn.net" or host.endswith(".csdn.net")

    @classmethod
    def _validation_cookie_header(cls, raw: str) -> str:
        parsed = urlsplit(cls.USER_STATUS_URL)
        host = (parsed.hostname or "").lower()
        path = parsed.path or "/"
        secure = parsed.scheme == "https"
        values: dict[str, tuple[int, str]] = {}
        for cookie in parse_cookie_text(raw, default_domain="csdn.net"):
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
        if not values or any(
            name not in values for name in cls.required_cookies
        ):
            return ""
        return "; ".join(
            f"{name}={value}" for name, (_, value) in values.items()
        )

    @classmethod
    def _parse_user(cls, data: object) -> PlatformUser:
        profile = data if isinstance(data, dict) else {}
        for key in ("user", "userInfo", "profile", "account"):
            nested = profile.get(key)
            if isinstance(nested, dict):
                profile = nested
                break
        user_id = ""
        for key in ("userId", "user_id", "id", "username", "userName"):
            value = profile.get(key)
            if isinstance(value, bool) or not isinstance(value, (str, int)):
                continue
            text = str(value).strip()
            if text:
                user_id = text
                break
        display_name = ""
        for key in (
            "nickname",
            "nickName",
            "displayName",
            "userName",
            "username",
            "name",
        ):
            value = profile.get(key)
            if isinstance(value, str) and value.strip():
                display_name = value.strip()[:200]
                break
        return PlatformUser(user_id=user_id, display_name=display_name)

    @staticmethod
    def _cookie_user(cookie_header: str) -> PlatformUser:
        cookies = dict(parse_cookie_header(cookie_header))
        user_id = (
            cookies.get("UserName") or cookies.get("UN") or cookies.get("p_uid") or ""
        ).strip()
        display_name = unquote(
            cookies.get("UserNick")
            or cookies.get("UN")
            or cookies.get("UserName")
            or ""
        ).strip()
        return PlatformUser(
            user_id=user_id[:200],
            display_name=display_name[:200],
        )

    @staticmethod
    def _message(payload: dict[str, Any], default: str) -> str:
        message = payload.get("message") or payload.get("msg")
        if isinstance(message, str) and message.strip():
            return message.strip()[:200]
        return default


class CSDNLogin(QRLogin):
    """Keep CSDN's credential check separate from the shared QR flow."""

    async def check(self, raw: str) -> bool | None:
        """Check CSDN cookies without changing shared login behavior.

        Args:
            raw: Configured Cookie header or Netscape cookie text.

        Returns:
            True for a verified account, False for missing or explicitly
            rejected credentials, or None when the result is inconclusive.
        """
        header = self._provider_type._validation_cookie_header(raw)
        if not header:
            return False
        try:
            async with aclosing(self._provider_type(self._config)) as provider:
                user = await provider.get_current_user(header)
        except CSDNCredentialsRejected:
            return False
        except httpx.HTTPStatusError as exc:
            return False if exc.response.status_code in {401, 403} else None
        return True if user is not None else None
