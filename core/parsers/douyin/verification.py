"""Handle Douyin SMS second-step verification inside the plugin page."""

import asyncio
import secrets

from astrbot.api import logger

from ...login.base import PlatformLoginError


class DouyinSMSCodeVerification:
    """Hold one Douyin SMS verification session.

    The login provider keeps its HTTP client alive while the shared QR login
    runner waits on ``wait()``.  The plugin page only receives
    ``public_payload()`` and submits the SMS code through ``submit()``.
    """

    KIND = "sms_code"
    CODE_LENGTH = 6
    TIMEOUT_SECONDS = 600
    RESEND_COMMAND = "resend"

    def __init__(
        self,
        provider,
        *,
        mobile: str = "",
        code_length: int = CODE_LENGTH,
    ) -> None:
        self._provider = provider
        self.id = secrets.token_urlsafe(18)
        self.mobile = mobile
        self.code_length = code_length if code_length > 0 else self.CODE_LENGTH
        self.available = True
        self.error = ""
        self._sent = False
        self._verified = False
        self._cancelled = False
        self._done = asyncio.Event()
        self._lock = asyncio.Lock()

    async def prepare(self) -> None:
        """Send the first verification code before showing the input form."""
        if self._sent or not self.available:
            return
        try:
            await self._provider._send_mfa_sms_code()
        except PlatformLoginError as exc:
            self._fail(str(exc))
            return
        except (ValueError, OSError) as exc:
            logger.warning(
                "Douyin SMS verification setup failed (%s)", type(exc).__name__
            )
            self._fail("抖音短信验证码发送失败，请稍后重试。")
            return
        self._sent = True

    async def wait(self) -> None:
        """Wait until the plugin page submits a valid SMS code."""
        if self._verified:
            return
        if self._cancelled:
            raise PlatformLoginError("抖音安全验证已取消。")
        if not self.available:
            raise PlatformLoginError(
                self.error or "抖音安全验证不可用，请重新发起登录。"
            )
        try:
            await asyncio.wait_for(self._done.wait(), timeout=self.TIMEOUT_SECONDS)
        except TimeoutError as exc:
            raise PlatformLoginError("抖音安全验证超时，请重新发起登录。") from exc
        if self._cancelled:
            raise PlatformLoginError("抖音安全验证已取消。")
        if not self._verified:
            raise PlatformLoginError(
                self.error or "抖音安全验证未通过，请重新发起登录。"
            )

    async def submit(self, result: str) -> dict:
        """Resend a code or validate one code submitted by the plugin page."""
        if not self.available:
            return {
                "success": False,
                "message": self.error or "抖音安全验证已失效，请重新发起登录。",
            }
        if self._done.is_set():
            return {"success": False, "message": "抖音安全验证已完成。"}
        cleaned = result.strip() if isinstance(result, str) else ""
        if cleaned == self.RESEND_COMMAND:
            return await self._resend()
        if (
            len(cleaned) != self.code_length
            or not cleaned.isdigit()
        ):
            return {
                "success": False,
                "message": f"请输入 {self.code_length} 位数字验证码。",
            }
        async with self._lock:
            if self._done.is_set():
                return {"success": False, "message": "抖音安全验证已完成。"}
            try:
                ticket, error = await self._provider._validate_mfa_sms_code(cleaned)
            except PlatformLoginError as exc:
                return {"success": False, "message": str(exc)}
            except (ValueError, OSError) as exc:
                logger.warning(
                    "Douyin SMS verification submit failed (%s)", type(exc).__name__
                )
                return {
                    "success": False,
                    "message": "抖音安全验证请求失败，请稍后重试。",
                }
            if not ticket:
                return {
                    "success": False,
                    "message": error or "验证码错误，请重试。",
                }
            self._verified = True
            self._sent = True
            self.available = False
            self._done.set()
            return {"success": True}

    def public_payload(self) -> dict:
        """Return the browser-safe part of this verification session."""
        payload = {
            "id": self.id,
            "kind": self.KIND,
            "provider": "douyin",
            "available": self.available and not self._verified,
            "mobile": self.mobile,
            "length": self.code_length,
            "sent": self._sent,
        }
        if self.mobile:
            payload["message"] = (
                f"验证码已发送至 {self.mobile}，"
                f"请输入 {self.code_length} 位验证码。"
            )
        else:
            payload["message"] = (
                f"验证码已发送，请输入 {self.code_length} 位验证码。"
            )
        if self.error:
            payload["error"] = self.error
        return payload

    def cancel(self) -> None:
        """Release a waiting QR login when the plugin page closes."""
        if self._verified:
            return
        self._cancelled = True
        self.available = False
        self._done.set()

    async def _resend(self) -> dict:
        async with self._lock:
            if self._done.is_set():
                return {"success": False, "message": "抖音安全验证已完成。"}
            try:
                await self._provider._send_mfa_sms_code()
            except PlatformLoginError as exc:
                return {"success": False, "message": str(exc)}
            except (ValueError, OSError) as exc:
                logger.warning(
                    "Douyin SMS verification resend failed (%s)", type(exc).__name__
                )
                return {
                    "success": False,
                    "message": "抖音短信验证码发送失败，请稍后重试。",
                }
            self._sent = True
            return {"sent": True, "message": "验证码已重新发送，请查收。"}

    def _fail(self, message: str) -> None:
        self.error = message
        self.available = False
