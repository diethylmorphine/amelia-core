"""Объекты личного Telegram: не зависят ни от telethon, ни от aiogram."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

REPLY = "reply"
IGNORE = "ignore"
ESCALATE = "escalate"
ASK = "ask"               # новый чат: спросить владельца, отвечать ли

# Служебные чаты Telegram (коды входа, уведомления): туда не пишем никогда.
SERVICE_CHATS = frozenset({"777000", "42777"})


@dataclass(frozen=True, slots=True)
class Incoming:
    """Сообщение из личного аккаунта, уже вынутое из библиотеки."""
    chat_id: str
    sender_id: str
    text: str
    message_id: int = 0
    sender_username: str = ""
    sender_name: str = ""
    chat_title: str = ""
    is_private: bool = True
    is_outgoing: bool = False
    sender_is_bot: bool = False
    sent_at: datetime | None = None       # aware, UTC; нужно для хроники
    reply_to_id: int = 0                  # на какое сообщение этого чата отвечают
    chat_is_bot: bool = False             # личка с ботом: туда Амелия не пишет
    is_forwarded: bool = False            # пересланное: слова не того, кто отправил

    def keys(self) -> set[str]:
        """Все имена, по которым сообщение может попасть в белый/чёрный список."""
        names = {self.chat_id, self.sender_id}
        if self.sender_username:
            names.add(self.sender_username.lstrip("@").lower())
        return {name for name in names if name}


@dataclass(frozen=True, slots=True)
class Decision:
    action: str
    reason: str = ""
