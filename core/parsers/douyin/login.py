"""Implement the Douyin QR login protocol."""

import base64
import binascii
import hashlib
import hmac
import json
import re
import secrets
import string
import time
import uuid
from datetime import datetime, timezone
from urllib.parse import quote, urlencode, urljoin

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
from ...utils.cookie import (
    cookie_header_from_jar,
    parse_cookie_header,
)
from ...utils.url import (
    host_matches,
    is_trusted_https_url,
)
from .abogus import ABogus


class DouyinLoginProvider(QRLoginProvider):
    """Sign in to Douyin with its browser QR flow."""

    name = "douyin"
    display_name = "抖音"
    QR_GENERATE_PATH = "/passport/web/get_qrcode/"
    QR_POLL_PATH = "/passport/web/check_qrconnect/"
    QR_GENERATE_URL = f"https://www.douyin.com{QR_GENERATE_PATH}"
    QR_POLL_URL = f"https://www.douyin.com{QR_POLL_PATH}"
    TTWID_REGISTER_URL = "https://ttwid.bytedance.com/ttwid/union/register/"
    LOGIN_SERVICE_URL = "https://www.douyin.com/"
    QR_NEXT_URL = "https://www.douyin.com"
    CURRENT_USER_URL = "https://www.douyin.com/aweme/v1/web/user/profile/self/"
    WEB_APP_KEY = "163e7ce78d58971a41f5b969996d85c2"
    PASSPORT_JSSDK_VERSION = "3.4.25"
    PASSPORT_EXTRAS = {
        "is_new_login": "1",
        "need_logo": "false",
        "need_short_url": "true",
        "next": QR_NEXT_URL,
    }
    ACCOUNT_SDK_SOURCE_INFO = (
        '{"hardwareConcurrency":8,"webdriver":false,"chromedriver":false,'
        '"plugins":3,"innerHeight":900,"innerWidth":1600,"outerHeight":1000,'
        '"outerWidth":1600,"custom":{}}'
    )
    QR_EXPIRES_IN_SECONDS = 180
    MAX_RESPONSE_BYTES = 64 * 1024
    MAX_QR_IMAGE_BYTES = 512 * 1024
    MAX_QR_IMAGE_SOURCE_LENGTH = 64 * 1024
    MAX_LOGIN_REDIRECTS = 5
    COOKIE_NAMES = (
        "sessionid",
        "sessionid_ss",
        "sid_guard",
        "sid_tt",
        "uid_tt",
        "uid_tt_ss",
        "ttwid",
    )
    LOGIN_HOST_SUFFIXES = ("douyin.com", "iesdouyin.com")
    QR_IMAGE_HOST_SUFFIXES = (
        "douyinpic.com",
        "byteimg.com",
        "douyincdn.com",
        "pstatp.com",
        "bytedance.com",
    )
    USER_AGENT = (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/136.0.0.0 Safari/537.36"
    )
    # Kept for the profile query API, which uses the older common parameters.
    COMMON_PARAMS = {
        "aid": "6383",
        "account_sdk_source": "sso",
        "device_platform": "web_app",
        "sdk_version": "2.2.5_beta.1",
        "language": "zh",
    }
    API_HEADERS = {
        "Accept": "application/json, text/plain, */*",
        "Origin": "https://www.douyin.com",
        "Referer": LOGIN_SERVICE_URL,
        "User-Agent": USER_AGENT,
    }
    PASSPORT_HEADERS = {
        "Accept": "application/json, text/javascript",
        "Accept-Language": "zh-CN,zh;q=0.9",
        "Origin": "https://www.douyin.com",
        "Referer": LOGIN_SERVICE_URL,
        "User-Agent": USER_AGENT,
        "web-sdk-version": "1",
    }
    CALLBACK_HEADERS = {
        "Accept": "text/html,application/xhtml+xml,application/json,*/*",
        "Referer": LOGIN_SERVICE_URL,
        "User-Agent": USER_AGENT,
    }
    _HTML_VERIFICATION_MARKERS = (
        "captcha",
        "secsdk-captcha",
        "verifycenter",
        "verify_center",
        "人机验证",
        "安全验证",
        "设备验证",
    )
    _SESSION_KEY_PATTERN = re.compile(r"[A-Za-z0-9._~=-]{1,512}")
    _COOKIE_VALUE_PATTERN = re.compile(
        r"[\x21\x23-\x2b\x2d-\x3a\x3c-\x5b\x5d-\x7e]{1,4096}"
    )
    _REDIRECT_STATUS_CODES = frozenset({301, 302, 303, 307, 308})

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
                "User-Agent": self.USER_AGENT,
                "Referer": self.LOGIN_SERVICE_URL,
            },
        )
        self._load_configured_ttwid(config)
        self._abogus = ABogus(self.USER_AGENT)
        self._web_id = self._generate_web_id()
        self._verify_portrait = f"{self._generate_uuid4()}.login"
        self._biz_trace_id = secrets.token_hex(4)
        self._ms_token = "".join(
            secrets.choice(string.ascii_letters + string.digits)
            for _ in range(156)
        )
        self._client.cookies.set(
            "s_v_web_id",
            self._web_id,
            domain=".douyin.com",
            path="/",
        )

    async def create_qr_challenge(self) -> QRLoginChallenge:
        """Create a platform QR challenge.

        Returns:
            The challenge, QR image, and lifetime.
        """
        await self._ensure_ttwid()
        query_params = self._signed_query_params(self.PASSPORT_EXTRAS)
        url = self._build_signed_url(
            self.QR_GENERATE_PATH,
            query_params,
        )
        payload = await self._get_payload(
            url,
            headers=self._passport_headers(self.QR_GENERATE_PATH),
        )
        data = payload.get("data")
        if not isinstance(data, dict):
            raise PlatformLoginError("抖音暂时无法创建登录二维码，请稍后重试。")

        session_key = str(data.get("token") or "")
        if self._SESSION_KEY_PATTERN.fullmatch(session_key) is None:
            raise PlatformLoginError("抖音返回了无效的二维码登录信息。")
        qr_image = await self._decode_qr_image(str(data.get("qrcode") or ""))

        expires_in = self.QR_EXPIRES_IN_SECONDS
        expire_time = data.get("expire_time")
        if isinstance(expire_time, int) and not isinstance(expire_time, bool):
            if expire_time > 10**12:
                expire_time //= 1000
            remaining = expire_time - int(time.time())
            if 0 < remaining <= self.QR_EXPIRES_IN_SECONDS:
                expires_in = remaining
        return QRLoginChallenge(
            session_key=session_key,
            image_bytes=qr_image,
            expires_in_seconds=expires_in,
        )

    async def poll_qr_status(self, session_key: str) -> LoginPollResult:
        """Poll the current QR challenge.

        Args:
            session_key: The challenge identifier.

        Returns:
            The poll state and any confirmed account credentials.
        """
        if self._SESSION_KEY_PATTERN.fullmatch(session_key) is None:
            raise PlatformLoginError("抖音登录会话无效，请重新发起登录。")

        form_fields = {
            "need_logo": "false",
            "is_frontier": "true",
            "token": session_key,
            "is_new_login": "1",
            "next": self.QR_NEXT_URL,
            "need_short_url": "true",
        }
        form_body = urlencode(form_fields)
        query_params = self._signed_query_params(body=form_fields)
        url = self._build_signed_url(
            self.QR_POLL_PATH,
            query_params,
            body=form_body,
            content_type="application/x-www-form-urlencoded",
        )
        payload = await self._get_payload(
            url,
            method="POST",
            headers={
                **self._passport_headers(self.QR_POLL_PATH),
                "Content-Type": "application/x-www-form-urlencoded",
            },
            content=form_body,
        )
        data = payload.get("data")
        if not isinstance(data, dict):
            raise PlatformLoginError("抖音登录状态查询失败，请稍后重试。")

        status = str(data.get("status") or "").lower()
        if status in {"1", "new"}:
            return LoginPollResult(LoginPollState.WAITING)
        if status in {"2", "scanned"}:
            return LoginPollResult(LoginPollState.SCANNED)
        if status in {"4", "5", "expired", "refused"}:
            return LoginPollResult(LoginPollState.EXPIRED)
        if status in {"3", "confirmed"}:
            redirect_url = str(data.get("redirect_url") or "")
            if redirect_url:
                if not self._is_trusted_https_url(
                    redirect_url, self.LOGIN_HOST_SUFFIXES
                ):
                    raise PlatformLoginError("抖音返回了无效的登录确认信息。")
                await self._complete_login_redirects(redirect_url)
            cookie_header = self._cookie_header()
            if not any(
                f"{name}=" in cookie_header for name in ("sessionid", "sessionid_ss")
            ):
                raise PlatformLoginError("抖音登录成功，但响应中缺少有效登录凭据。")
            return LoginPollResult(LoginPollState.SUCCESS, cookie_header)
        raise PlatformLoginError("抖音返回了无法识别的登录状态，请重新发起登录。")

    def _base_passport_params(self) -> dict[str, str]:
        return {
            "account_app_language": "zh-CN",
            "account_sdk_source": "web",
            "account_sdk_source_info": self._xor5_hex(
                self.ACCOUNT_SDK_SOURCE_INFO
            ),
            "aid": "6383",
            "biz_trace_id": self._biz_trace_id,
            "device_platform": "web_app",
            "fp": self._web_id,
            "verifyFp": self._web_id,
            "is_from_iesaccountsaas": "1",
            "is_from_ttaccountsdk": "1",
            "language": "zh",
            "passport_jssdk_type": "normal",
            "passport_jssdk_version": self.PASSPORT_JSSDK_VERSION,
            "p_bd": "1.0.1.19-fix.01",
            "p_ca": "4.0.26",
            "p_ca_real": "1.0.0.1152",
            "p_js_t": "pro",
            "p_js_v": "3.4.25",
            "p_ui": "2.4.28",
            "p_ver": "1.1.4-beta.5",
            "p_ver_real": "0",
            "p_zt": "3.3.45",
            "request_host": "https%3A%2F%2Fwww.douyin.com",
            "ts": self._noon_timestamp(),
        }

    def _signed_query_params(
        self,
        extra: dict[str, str] | None = None,
        *,
        body: dict[str, str] | None = None,
    ) -> dict[str, str]:
        params = self._base_passport_params()
        if extra:
            params.update(extra)
        params["p_ts"] = str(int(time.time() * 1000))
        p_no_fields = {
            "p_bd": params["p_bd"],
            "p_ca": params["p_ca"],
            "p_ts": params["p_ts"],
            "p_ver": params["p_ver"],
            "p_zt": params["p_zt"],
            "passport_jssdk_version": params["passport_jssdk_version"],
        }
        p_no_source = "&".join(
            f"{key}={p_no_fields[key]}" for key in sorted(p_no_fields)
        )
        params["p_no"] = hashlib.sha256(p_no_source.encode("utf-8")).hexdigest()
        sign, qs = self._query_signature(params, body or {})
        params["sign"] = sign
        params["qs"] = qs
        params["msToken"] = self._ms_token
        return params

    def _query_signature(
        self,
        params: dict[str, str],
        body: dict[str, str],
    ) -> tuple[str, str]:
        sign_keys = sorted(params)[:10]
        query_string = "&".join(f"{key}={params[key]}" for key in sign_keys)
        body_string = "&".join(
            f"{key}={body[key]}" for key in sorted(body)
        )
        sign_source = f"{query_string}&{body_string}&app_key={self.WEB_APP_KEY}"
        sign = hashlib.sha256(sign_source.encode("utf-8")).hexdigest()
        qs = self._xor5_hex(",".join(sign_keys))
        return sign, qs

    def _build_signed_url(
        self,
        path: str,
        params: dict[str, str],
        *,
        body: str = "",
        content_type: str = "",
    ) -> str:
        query = urlencode(params)
        try:
            a_bogus = self._abogus.get_value(
                query,
                body=body,
                content_type=content_type,
            )
        except ValueError as exc:
            raise PlatformLoginError("抖音登录签名计算失败，请稍后重试。") from exc
        return (
            f"https://www.douyin.com{path}?{query}"
            f"&a_bogus={quote(a_bogus, safe='')}"
        )

    def _passport_headers(self, path: str) -> dict[str, str]:
        timestamp = self._noon_timestamp()
        headers = {
            **self.PASSPORT_HEADERS,
            "x-tt-passport-aid-sign": self._aid_sign(path, timestamp),
            "x-tt-passport-verify-portrait": self._verify_portrait,
            "x-tt-passport-trace-id": self._biz_trace_id,
        }
        csrf_token = self._passport_csrf_token()
        if csrf_token:
            headers["x-tt-passport-csrf-token"] = csrf_token
        return headers

    def _aid_sign(self, path: str, timestamp: str) -> str:
        prk = hmac.new(
            timestamp.encode("utf-8"),
            self.WEB_APP_KEY.encode("utf-8"),
            hashlib.sha256,
        ).digest()
        okm = hmac.new(prk, b"\x01", hashlib.sha256).digest()[:32]
        content = f"aid=6383&path={path}&ts={timestamp}"
        return hmac.new(okm, content.encode("utf-8"), hashlib.sha256).hexdigest()

    def _passport_csrf_token(self) -> str:
        for cookie in self._client.cookies.jar:
            if cookie.name in {
                "passport_csrf_token",
                "passport_csrf_token_default",
            }:
                if cookie.value and self._is_safe_cookie_value(cookie.value):
                    return cookie.value
        return ""

    @staticmethod
    def _noon_timestamp() -> str:
        now = datetime.now().astimezone()
        noon = datetime(
            now.year,
            now.month,
            now.day,
            12,
            tzinfo=timezone.utc,
        )
        return str(int(noon.timestamp()))

    @staticmethod
    def _xor5_hex(value: str) -> str:
        return "".join(f"{byte ^ 5:02x}" for byte in value.encode("utf-8"))

    @staticmethod
    def _generate_uuid4() -> str:
        return str(uuid.uuid4())

    @staticmethod
    def _generate_web_id() -> str:
        alphabet = string.ascii_letters + string.digits

        def part(length: int) -> str:
            return "".join(secrets.choice(alphabet) for _ in range(length))

        return (
            f"verify_{part(8)}_{part(8)}_{part(4)}_{part(4)}"
            f"_{part(4)}_{part(12)}"
        )

    async def get_current_user(self, cookie_header: str) -> PlatformUser | None:
        payload = await self._get_payload(
            self.CURRENT_USER_URL,
            headers={**self.API_HEADERS, "Cookie": cookie_header},
            params=self.COMMON_PARAMS,
        )
        if payload.get("status_code") != 0:
            return None
        user = payload.get("user")
        if not isinstance(user, dict):
            return None
        user_id = str(user.get("uid") or user.get("short_id") or "").strip()
        display_name = str(user.get("nickname") or "").strip()
        if not user_id and not display_name:
            return None
        return PlatformUser(user_id=user_id, display_name=display_name)

    async def _ensure_ttwid(self) -> None:
        """Prepare Douyin's anonymous login session using a configured or issued cookie."""
        if self._has_ttwid():
            return

        payload = await self._get_payload(
            self.TTWID_REGISTER_URL,
            method="POST",
            headers=self.API_HEADERS,
            json={
                "region": "cn",
                "aid": 6383,
                "needFid": False,
                "service": "www.douyin.com",
                "union": True,
                "fid": "",
            },
        )
        if self._has_ttwid():
            return

        redirect_url = str(payload.get("redirect_url") or "")
        if not self._is_trusted_https_url(redirect_url, self.LOGIN_HOST_SUFFIXES):
            raise PlatformLoginError("抖音匿名会话返回了不安全的回调地址。")
        await self._complete_ttwid_callback(redirect_url)
        if not self._has_ttwid():
            raise PlatformLoginError("抖音匿名会话初始化失败，请稍后重试。")

    async def _complete_ttwid_callback(self, callback_url: str) -> None:
        """Complete the anonymous session callback within Douyin's domains.

        Args:
            callback_url: Validated callback URL returned by Douyin.
        """
        current_url = callback_url
        for _ in range(self.MAX_LOGIN_REDIRECTS + 1):
            if not self._is_trusted_https_url(current_url, self.LOGIN_HOST_SUFFIXES):
                raise PlatformLoginError("抖音匿名会话返回了不安全的重定向。")
            try:
                async with self._client.stream(
                    "GET",
                    current_url,
                    headers=self.CALLBACK_HEADERS,
                    follow_redirects=False,
                ) as response:
                    content = await read_login_response_body(
                        response,
                        limit=self.MAX_RESPONSE_BYTES,
                        platform=self.display_name,
                    )
                    if response.status_code not in self._REDIRECT_STATUS_CODES:
                        response.raise_for_status()
                        if self._has_ttwid():
                            return
                        if self._is_html_response(response, content):
                            self._raise_for_html_response(content)
                        return
                    location = response.headers.get("Location", "")
            except PlatformLoginError:
                raise
            except httpx.HTTPError as exc:
                raise PlatformLoginError(
                    "抖音匿名会话初始化请求失败，请稍后重试。"
                ) from exc
            if not location or len(location) > 2048:
                raise PlatformLoginError("抖音匿名会话返回了不安全的重定向。")
            current_url = urljoin(current_url, location)
        raise PlatformLoginError("抖音匿名会话重定向次数超过安全限制。")

    async def _get_payload(
        self,
        url: str,
        *,
        method: str = "GET",
        **kwargs,
    ) -> dict:
        try:
            content, content_type = await self._read_limited_response(
                url,
                method=method,
                limit=self.MAX_RESPONSE_BYTES,
                **kwargs,
            )
            if self._is_html_content(content_type, content):
                self._raise_for_html_response(content)
            payload = json.loads(content)
        except PlatformLoginError:
            raise
        except (httpx.HTTPError, ValueError) as exc:
            raise PlatformLoginError("抖音登录服务请求失败，请稍后重试。") from exc
        if not isinstance(payload, dict):
            raise PlatformLoginError("抖音登录服务返回了无效响应。")
        if self._requires_verification(payload):
            raise self._verification_error()
        return payload

    async def _decode_qr_image(self, value: str) -> bytes:
        value = value.strip()
        if not value or len(value) > self.MAX_QR_IMAGE_SOURCE_LENGTH:
            raise PlatformLoginError("抖音返回了无效的登录二维码图片。")
        if value.startswith("data:image/"):
            header, separator, encoded = value.partition(",")
            if not separator or ";base64" not in header.lower():
                raise PlatformLoginError("抖音返回了无效的登录二维码图片。")
        elif value.startswith(("http://", "https://")):
            if (
                len(value) > 2048
                or not self._is_trusted_https_url(
                    value, self.QR_IMAGE_HOST_SUFFIXES
                )
            ):
                raise PlatformLoginError("抖音返回了无效的登录二维码图片。")
            return await self._download_qr_image(value)
        else:
            encoded = value
        try:
            content = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise PlatformLoginError("抖音返回了无效的登录二维码图片。") from exc
        return self._validate_qr_image(content)

    async def _download_qr_image(self, url: str) -> bytes:
        try:
            content, content_type = await self._read_limited_response(
                url,
                limit=self.MAX_QR_IMAGE_BYTES,
            )
        except PlatformLoginError:
            raise
        except httpx.HTTPError as exc:
            raise PlatformLoginError("抖音登录二维码获取失败，请稍后重试。") from exc
        return self._validate_qr_image(content, content_type)

    def _validate_qr_image(
        self,
        content: bytes,
        content_type: str = "",
    ) -> bytes:
        supported_signature = (
            content.startswith(b"\x89PNG\r\n\x1a\n")
            or content.startswith(b"\xff\xd8\xff")
            or (content.startswith(b"RIFF") and content[8:12] == b"WEBP")
        )
        if content_type:
            supported_type = content_type.split(";", 1)[0].strip() in {
                "image/jpeg",
                "image/png",
                "image/webp",
            }
            if not supported_type:
                supported_signature = False
        if (
            not content
            or len(content) > self.MAX_QR_IMAGE_BYTES
            or not supported_signature
        ):
            raise PlatformLoginError("抖音返回了无效的登录二维码图片。")
        return content

    async def _read_limited_response(
        self,
        url: str,
        *,
        method: str = "GET",
        limit: int,
        **kwargs,
    ) -> tuple[bytes, str]:
        async with self._client.stream(
            method,
            url,
            follow_redirects=False,
            **kwargs,
        ) as response:
            if response.is_redirect:
                raise PlatformLoginError("抖音登录服务返回了不安全的重定向。")
            response.raise_for_status()
            content = await read_login_response_body(
                response,
                limit=limit,
                platform=self.display_name,
            )
            return content, response.headers.get("Content-Type", "").lower()

    async def _complete_login_redirects(self, redirect_url: str) -> None:
        current_url = redirect_url
        for _ in range(self.MAX_LOGIN_REDIRECTS + 1):
            if not self._is_trusted_https_url(current_url, self.LOGIN_HOST_SUFFIXES):
                raise PlatformLoginError("抖音返回了无效的登录确认信息。")
            try:
                async with self._client.stream("GET", current_url) as response:
                    if response.status_code not in self._REDIRECT_STATUS_CODES:
                        response.raise_for_status()
                        return
                    location = response.headers.get("Location", "")
            except httpx.HTTPError as exc:
                raise PlatformLoginError("抖音登录确认请求失败，请稍后重试。") from exc
            if not location:
                raise PlatformLoginError("抖音返回了无效的登录确认信息。")
            if len(location) > 2048:
                raise PlatformLoginError("抖音返回了无效的登录确认信息。")
            current_url = urljoin(current_url, location)
        raise PlatformLoginError("抖音登录确认重定向次数超过安全限制。")

    def _cookie_header(self) -> str:
        return cookie_header_from_jar(
            self._client.cookies.jar,
            self.COOKIE_NAMES,
            domain_allowed=self._is_trusted_cookie_domain,
            value_allowed=self._is_safe_cookie_value,
        )

    def _load_configured_ttwid(self, config: PluginConfig) -> None:
        """Process the platform login response."""
        configured_cookies = parse_cookie_header(config.get_cookies(self.name))
        for name, value in configured_cookies:
            if name != "ttwid" or not self._is_safe_cookie_value(value):
                continue
            self._client.cookies.set(
                "ttwid",
                value,
                domain=".douyin.com",
                path="/",
            )
            return

    def _has_ttwid(self) -> bool:
        return any(
            cookie.name == "ttwid"
            and bool(cookie.value)
            and self._is_safe_cookie_value(cookie.value)
            and self._is_trusted_cookie_domain(
                str(cookie.domain or "").lstrip(".").lower()
            )
            for cookie in self._client.cookies.jar
        )

    @staticmethod
    def _is_safe_cookie_value(value: str) -> bool:
        return DouyinLoginProvider._COOKIE_VALUE_PATTERN.fullmatch(value) is not None

    @classmethod
    def _is_trusted_cookie_domain(cls, domain: str) -> bool:
        return host_matches(domain, cls.LOGIN_HOST_SUFFIXES)

    @staticmethod
    def _requires_verification(payload: dict) -> bool:
        for container in (payload, payload.get("data")):
            if not isinstance(container, dict):
                continue
            if container.get("error_code") in (4031, "4031"):
                return True
            if any(
                container.get(name)
                for name in (
                    "captcha",
                    "verify_ticket",
                    "verify_center_decision_conf",
                )
            ):
                return True
        return False

    @classmethod
    def _raise_for_html_response(cls, content: bytes) -> None:
        text = (
            content[: cls.MAX_RESPONSE_BYTES].decode("utf-8", errors="ignore").lower()
        )
        if any(marker in text for marker in cls._HTML_VERIFICATION_MARKERS):
            raise cls._verification_error()
        raise PlatformLoginError("抖音登录服务返回了无效响应。")

    @staticmethod
    def _is_html_content(content_type: str, content: bytes) -> bool:
        return "text/html" in content_type or content.lstrip().startswith(b"<")

    @classmethod
    def _is_html_response(cls, response: httpx.Response, content: bytes) -> bool:
        return cls._is_html_content(
            response.headers.get("Content-Type", "").lower(),
            content,
        )

    @staticmethod
    def _verification_error() -> PlatformVerificationRequired:
        return PlatformVerificationRequired(
            "抖音登录触发了平台人机或设备验证，"
            "当前私聊流程无法继续，请稍后重试或手工配置 Cookies。"
        )

    @staticmethod
    def _is_trusted_https_url(url: str, host_suffixes: tuple[str, ...]) -> bool:
        return is_trusted_https_url(url, host_suffixes)
