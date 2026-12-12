from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, ClassVar, Optional

LOGGER = logging.getLogger(__name__)


@dataclass
class IncomingMessage:
    channel: str
    account_id: str
    chat_id: str
    chat_type: str
    message_id: str
    sender_id: str
    text: str
    raw: Any = None
    business_id: str = ""  # Stable provider event ID across delivery attempts.


@dataclass(frozen=True)
class OutgoingImage:
    image_id: str


@dataclass(frozen=True)
class OutgoingFile:
    document_id: str
    filename: str


@dataclass
class OutgoingMessage:
    chat_id: str
    text: str
    reply_to_message_id: Optional[str] = None
    images: list[OutgoingImage] = field(default_factory=list)
    files: list[OutgoingFile] = field(default_factory=list)


MessageHandler = Callable[[IncomingMessage], Awaitable[None]]


class Channel(ABC):
    """One configured bot identity on one messaging platform."""

    channel_id: ClassVar[str]
    supports_streaming: bool = False
    supports_reference_images: bool = False
    supports_source_files: bool = False
    hides_reference_markers: bool = False
    account_id: str

    def __init__(self) -> None:
        self._handler: Optional[MessageHandler] = None

    def set_message_handler(self, handler: MessageHandler) -> None:
        self._handler = handler

    def allows_reference_image(
        self,
        chunk: dict[str, Any],
        *,
        dialog_allows_pdf_images: bool = False,
    ) -> bool:
        """Return whether this channel may deliver an image from a reference chunk."""
        return True

    async def _dispatch(self, message: IncomingMessage) -> None:
        if self._handler is None:
            return
        try:
            await self._handler(message)
        except Exception:  # framework boundary — keep one bad msg from killing the channel
            LOGGER.error("[%s:%s] handler error", self.channel_id, self.account_id, exc_info=True)

    async def send_stream(
        self,
        message: OutgoingMessage,
        stream_id: str,
        finish: bool,
    ) -> bool | None:
        """Send a streaming update, falling back to one final ordinary message."""
        if finish:
            return await self.send(message)
        return None

    @abstractmethod
    async def start(self) -> None: ...

    @abstractmethod
    async def stop(self) -> None: ...

    @abstractmethod
    async def send(self, message: OutgoingMessage) -> bool | None:
        """Send a message and return acknowledgement when supported.

        Channels that can confirm delivery return ``True`` or ``False``.
        Legacy channel adapters may continue to return ``None``.
        """
