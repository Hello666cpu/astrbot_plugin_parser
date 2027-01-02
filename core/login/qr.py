"""Convert a platform QR login into service events."""

import asyncio
from collections.abc import AsyncGenerator
from contextlib import aclosing
from io import BytesIO

import httpx
import qrcode
from astrbot.api import logger
from PIL import Image

from ..config import PluginConfig
from ..models import LoginEvent, LoginStatus
from ..models.login import LoginCredential
from ..utils.cookie import is_safe_cookie_value, parse_cookie_header
from .base import (
    LoginPollState,
    PlatformBrowserCookieRequired,
    PlatformLoginError,
    PlatformVerificationRequired,
    QRLoginProvider,
)


class QRLogin:
    """Bridge a platform provider to the existing login service."""

    def __init__(
        self, config: PluginConfig, provider_type: type[QRLoginProvider]
    ) -> None:
        self._config = config
        self._provider_type = provider_type

    async def run(self) -> AsyncGenerator[LoginEvent | LoginCredential, None]:
        """Poll a QR code until the platform confirms or rejects it.

        Yields:
            Login events and the credential issued by a confirmed sign-in.
        """

        async def prepare_verification(verification):
            prepare = getattr(verification, "prepare", None)
            if callable(prepare):
                try:
                    await prepare()
                except PlatformLoginError as error:
                    return None, LoginEvent(LoginStatus.FAILED, message=str(error))
            return verification, None

        async def resolve_verification(exc: PlatformVerificationRequired):
            verification = getattr(exc, "verification", None)
            if verification is None:
                return None, None
            return await prepare_verification(verification)

        try:
            async with aclosing(self._provider_type(self._config)) as provider:
                while True:
                    challenge = None
                    while challenge is None:
                        try:
                            challenge = await provider.create_qr_challenge()
                        except PlatformVerificationRequired as exc:
                            verification, failure = await resolve_verification(exc)
                            if failure is not None:
                                yield failure
                                return
                            if verification is None:
                                yield LoginEvent(LoginStatus.VERIFICATION_REQUIRED)
                                return
                            yield LoginEvent(
                                LoginStatus.VERIFICATION_REQUIRED,
                                verification=verification,
                            )
                            if not getattr(verification, "available", True):
                                return
                            wait = getattr(verification, "wait", None)
                            try:
                                if callable(wait):
                                    await wait()
                            except PlatformLoginError as error:
                                yield LoginEvent(LoginStatus.FAILED, message=str(error))
                                return

                    loop = asyncio.get_running_loop()
                    deadline = loop.time() + challenge.expires_in_seconds
                    yield LoginEvent(
                        LoginStatus.QR_READY,
                        qr_code=self._normalize_qr_image(challenge.image_bytes),
                    )
                    scanned = False
                    restart = False
                    while (remaining := deadline - loop.time()) > 0:
                        try:
                            poll = await asyncio.wait_for(
                                provider.poll_qr_status(challenge.session_key),
                                remaining,
                            )
                        except PlatformVerificationRequired as exc:
                            verification, failure = await resolve_verification(exc)
                            if failure is not None:
                                yield failure
                                return
                            if verification is None:
                                yield LoginEvent(LoginStatus.VERIFICATION_REQUIRED)
                                return
                            yield LoginEvent(
                                LoginStatus.VERIFICATION_REQUIRED,
                                verification=verification,
                            )
                            if not getattr(verification, "available", True):
                                return
                            wait = getattr(verification, "wait", None)
                            try:
                                if callable(wait):
                                    await wait()
                            except PlatformLoginError as error:
                                yield LoginEvent(LoginStatus.FAILED, message=str(error))
                                return
                            restart = True
                            break
                        if poll.verification is None and poll.extend_seconds > 0:
                            deadline = max(
                                deadline,
                                loop.time() + poll.extend_seconds,
                            )
                        if poll.qr_code is not None:
                            yield LoginEvent(
                                LoginStatus.QR_READY,
                                qr_code=self._normalize_qr_image(poll.qr_code),
                                message=poll.message,
                            )
                            scanned = False
                        if poll.verification is not None:
                            verification, failure = await prepare_verification(
                                poll.verification
                            )
                            if failure is not None:
                                yield failure
                                return
                            if verification is None:
                                yield LoginEvent(LoginStatus.VERIFICATION_REQUIRED)
                                return
                            yield LoginEvent(
                                LoginStatus.VERIFICATION_REQUIRED,
                                verification=verification,
                            )
                            if not getattr(verification, "available", True):
                                return
                            wait = getattr(verification, "wait", None)
                            try:
                                if callable(wait):
                                    await wait()
                            except PlatformLoginError as error:
                                yield LoginEvent(LoginStatus.FAILED, message=str(error))
                                return
                            if poll.extend_seconds > 0:
                                deadline = max(
                                    deadline,
                                    loop.time() + poll.extend_seconds,
                                )
                            continue
                        if poll.state is LoginPollState.SUCCESS:
                            if poll.cookie_header:
                                yield LoginCredential(poll.cookie_header)
                            else:
                                yield LoginEvent(LoginStatus.CREDENTIALS_REJECTED)
                            return
                        if poll.state is LoginPollState.REFUSED:
                            yield LoginEvent(LoginStatus.REFUSED)
                            return
                        if poll.state is LoginPollState.EXPIRED:
                            yield LoginEvent(LoginStatus.EXPIRED)
                            return
                        if poll.state is LoginPollState.SCANNED and not scanned:
                            scanned = True
                            yield LoginEvent(LoginStatus.SCANNED)
                        await asyncio.sleep(
                            min(2, max(0, deadline - loop.time()))
                        )
                    if restart:
                        continue
                    yield LoginEvent(LoginStatus.EXPIRED)
                    return
        except PlatformVerificationRequired:
            yield LoginEvent(LoginStatus.VERIFICATION_REQUIRED)
        except PlatformBrowserCookieRequired:
            yield LoginEvent(LoginStatus.BROWSER_COOKIE_REQUIRED)
        except TimeoutError:
            yield LoginEvent(LoginStatus.TIMEOUT)
        except (
            ValueError,
            OSError,
            ImportError,
            httpx.HTTPError,
            Image.DecompressionBombError,
        ) as exc:
            logger.warning(
                "%s QR login failed (%s)", self._provider_type.name, type(exc).__name__
            )
            yield LoginEvent(LoginStatus.FAILED)

    @staticmethod
    def _normalize_qr_image(image_bytes: bytes) -> bytes:
        with Image.open(
            BytesIO(image_bytes),
            formats=("PNG", "JPEG", "WEBP"),
        ) as image:
            if max(image.size) > 2048:
                raise PlatformLoginError("Oversized QR image")
            output = BytesIO()
            image.save(output, format="PNG")
            return output.getvalue()

    async def check(self, raw: str) -> bool | None:
        """Check configured credentials with the platform's account endpoint.

        Args:
            raw: Configured Cookie header.

        Returns:
            True for a verified account, False for missing or rejected
            credentials, or None when the result is inconclusive.
        """
        cookies = dict(parse_cookie_header(raw))
        if any(
            not is_safe_cookie_value(cookies.get(name))
            for name in self._provider_type.required_cookies
        ):
            return False
        if not cookies or not all(
            is_safe_cookie_value(value) for value in cookies.values()
        ):
            return False
        header = "; ".join(f"{name}={value}" for name, value in cookies.items())
        try:
            async with aclosing(self._provider_type(self._config)) as provider:
                user = await provider.get_current_user(header)
        except httpx.HTTPStatusError as exc:
            return False if exc.response.status_code == 401 else None
        return True if user is not None else None


def render_login_qr_png(value: str) -> bytes:
    """Render a verified platform login URL as a QR image.

    Args:
        value: Platform login URL.

    Returns:
        PNG image bytes.
    """
    with BytesIO() as output:
        qrcode.make(value).save(output)
        return output.getvalue()
