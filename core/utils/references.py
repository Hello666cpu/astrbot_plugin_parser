"""Remember delivered posts so quoted follow-up questions can resolve them."""

from __future__ import annotations

import time
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from typing import Callable

from ..models import Post


@dataclass(slots=True)
class _Reference:
    session_id: str
    post: Post
    created_at: float
    message_ids: set[str] = field(default_factory=set)


class PostReferenceStore:
    """Map delivered bot messages to the parsed post they presented.

    Entries are scoped by session so a quote from another group can never
    select a post from elsewhere. Message IDs are the primary key; URL, title,
    and single-recent-post fallbacks cover adapters that do not expose sent
    message IDs.
    """

    def __init__(
        self,
        *,
        ttl: float = 24 * 60 * 60,
        max_entries: int = 512,
        max_session_entries: int = 32,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._ttl = max(0.0, float(ttl))
        self._max_entries = max(1, int(max_entries))
        self._max_session_entries = max(1, int(max_session_entries))
        self._clock = clock
        self._by_message_id: OrderedDict[tuple[str, str], _Reference] = OrderedDict()
        self._by_session: dict[str, deque[_Reference]] = {}

    def _evict_oldest_message_id(self) -> None:
        if not self._by_message_id:
            return
        (session_id, message_id), reference = self._by_message_id.popitem(last=False)
        reference.message_ids.discard(message_id)
        if reference.message_ids:
            return
        entries = self._by_session.get(session_id)
        if not entries:
            return
        remaining = deque(entry for entry in entries if entry is not reference)
        if remaining:
            self._by_session[session_id] = remaining
        else:
            self._by_session.pop(session_id, None)

    def _prune(self) -> None:
        now = self._clock()
        cutoff = now - self._ttl
        for session_id, entries in list(self._by_session.items()):
            while entries and entries[0].created_at < cutoff:
                expired = entries.popleft()
                for message_id in expired.message_ids:
                    if (
                        self._by_message_id.get((session_id, message_id)) is expired
                    ):
                        self._by_message_id.pop((session_id, message_id), None)
            if not entries:
                self._by_session.pop(session_id, None)
        while len(self._by_message_id) > self._max_entries:
            self._evict_oldest_message_id()

    def record(
        self,
        session_id: str,
        post: Post,
        message_id: str | int | None = None,
    ) -> None:
        """Remember that a post was delivered in a session.

        Args:
            session_id: Unified message origin of the destination chat.
            post: Parsed post that was sent.
            message_id: Sent message ID when the adapter exposes one.
        """
        if not session_id or post is None:
            return
        self._prune()
        normalized_id = (
            str(message_id)
            if isinstance(message_id, (str, int)) and str(message_id) not in {"", "0"}
            else None
        )
        entries = self._by_session.setdefault(session_id, deque())
        reference = entries[-1] if entries and entries[-1].post is post else None
        if reference is None:
            reference = _Reference(session_id, post, self._clock())
            entries.append(reference)
            while len(entries) > self._max_session_entries:
                dropped = entries.popleft()
                for dropped_id in dropped.message_ids:
                    if (
                        self._by_message_id.get((session_id, dropped_id))
                        is dropped
                    ):
                        self._by_message_id.pop((session_id, dropped_id), None)
        if normalized_id is not None:
            reference.message_ids.add(normalized_id)
            self._by_message_id[(session_id, normalized_id)] = reference
            self._by_message_id.move_to_end((session_id, normalized_id))
        while len(self._by_message_id) > self._max_entries:
            self._evict_oldest_message_id()

    @staticmethod
    def _quoted_text(reply: object) -> str:
        parts: list[str] = []
        for name in ("message_str", "text"):
            value = getattr(reply, name, None)
            if isinstance(value, str) and value:
                parts.append(value)
        chain = getattr(reply, "chain", None)
        if isinstance(chain, (list, tuple)):
            for segment in chain:
                value = getattr(segment, "text", None)
                if isinstance(value, str) and value:
                    parts.append(value)
        return "\n".join(parts)

    def lookup(
        self,
        session_id: str,
        reply: object,
        *,
        self_id: str = "",
    ) -> Post | None:
        """Resolve a quoted bot message to its stored post.

        Args:
            session_id: Unified message origin of the current chat.
            reply: Reply segment containing the quoted message metadata.
            self_id: Bot account ID used to limit the single-post fallback.

        Returns:
            The post referenced by the quote, or None when it cannot be resolved.
        """
        if not session_id or reply is None:
            return None
        self._prune()
        entries = self._by_session.get(session_id)
        if not entries:
            return None

        reply_id = getattr(reply, "id", None)
        if isinstance(reply_id, (str, int)) and str(reply_id) not in {"", "0"}:
            reference = self._by_message_id.get((session_id, str(reply_id)))
            if reference is not None:
                return reference.post

        quoted = self._quoted_text(reply)
        if quoted:
            for reference in reversed(entries):
                url = reference.post.url
                if url and url in quoted:
                    return reference.post
            normalized_quoted = " ".join(quoted.split())
            for reference in reversed(entries):
                title = " ".join((reference.post.title or "").split())
                if len(title) >= 4 and title in normalized_quoted:
                    return reference.post

        sender_id = getattr(reply, "sender_id", None)
        if (
            self_id
            and sender_id not in (None, "")
            and str(sender_id) == str(self_id)
            and len(entries) == 1
        ):
            return entries[-1].post
        return None
