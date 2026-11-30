"""Кому и когда автоответчик вправе отвечать.

Личный аккаунт — не бот: за спам или петлю двух автоответчиков Telegram
ограничит владельца, а не программу. Поэтому порядок проверок такой:
сначала всё, что гарантирует «никогда» (свои, боты, чёрный список),
потом доступ, потом эскалация, и только в конце — частота.
"""

from __future__ import annotations

import time
from collections import deque
from typing import Callable

from .acl import ALLOWED, DENIED, PENDING
from .models import ASK, ESCALATE, IGNORE, REPLY, SERVICE_CHATS, Decision, Incoming

HOUR = 3600.0


class ReplyPolicy:
    def __init__(self, config, clock: Callable[[], float] = time.monotonic, registry=None) -> None:
        self.config = config
        self.clock = clock
        # Без реестра — только списки .env, новые чаты молча игнорируются.
        self.registry = registry
        self.owner_id = str(config.owner_id or "")
        self._last_reply: dict[str, float] = {}
        self._recent: deque[float] = deque()

    def decide(self, message: Incoming) -> Decision:
        config = self.config
        keys = message.keys()

        if message.is_outgoing or (self.owner_id and message.sender_id == self.owner_id):
            return Decision(IGNORE, "self")
        if message.chat_id in SERVICE_CHATS:
            return Decision(IGNORE, "service")
        if message.sender_is_bot:
            return Decision(IGNORE, "bot")
        if not message.text.strip():
            return Decision(IGNORE, "empty")
        if keys & set(config.tg_blacklist):
            return Decision(IGNORE, "blacklist")

        status = self.registry.status(message.chat_id) if self.registry is not None else None
        if status == DENIED:
            return Decision(IGNORE, "denied")

        approved = status == ALLOWED
        allowed = bool(keys & set(config.tg_whitelist)) or approved
        # В группах без явного разрешения молчим всегда: там отвечают не нам.
        if not message.is_private and message.chat_id not in config.tg_whitelist and not approved:
            return Decision(IGNORE, "group")
        if config.tg_whitelist_only and not allowed:
            if self.registry is None:
                return Decision(IGNORE, "not_whitelisted")
            if status == PENDING:
                return Decision(IGNORE, "pending")      # уже спросили, ждём владельца
            return Decision(ASK, "new_chat")

        lowered = message.text.lower()
        if any(word and word in lowered for word in config.tg_escalation_keywords):
            return Decision(ESCALATE, "keyword")

        if not self.allows(message.chat_id):
            return Decision(IGNORE, "rate_limited")
        return Decision(REPLY)

    def permits(self, chat_id: str) -> bool:
        """Не запрещён ли чат прямо сейчас.

        Решение владельца может прийти, пока ответ ждёт паузы debounce,
        генерируется или «печатается», — поэтому его перепроверяют на каждом шаге.
        """
        if chat_id in self.config.tg_blacklist:
            return False
        return self.registry is None or self.registry.status(chat_id) != DENIED

    def allows(self, chat_id: str) -> bool:
        """Разрешён ли чат и укладывается ли ещё один ответ в лимиты частоты."""
        if not self.permits(chat_id):
            return False
        now = self.clock()
        while self._recent and now - self._recent[0] > HOUR:
            self._recent.popleft()
        if len(self._recent) >= self.config.tg_max_replies_per_hour:
            return False
        last = self._last_reply.get(chat_id)
        return last is None or now - last >= self.config.tg_reply_min_interval

    def cooldown(self, chat_id: str) -> float:
        """Сколько секунд осталось до следующего ответа в чате; 0 — можно сейчас.

        Если упёрлись только в паузу между ответами, сообщение не выбрасывают,
        а откладывают: иначе второй вопрос собеседника остаётся без ответа.
        """
        if not self.permits(chat_id) or self.replies_last_hour() >= self.config.tg_max_replies_per_hour:
            return 0.0
        last = self._last_reply.get(chat_id)
        if last is None:
            return 0.0
        return max(0.0, self.config.tg_reply_min_interval - (self.clock() - last))

    def replies_last_hour(self) -> int:
        now = self.clock()
        return sum(1 for stamp in self._recent if now - stamp <= HOUR)

    def record_reply(self, chat_id: str) -> None:
        now = self.clock()
        self._last_reply[chat_id] = now
        self._recent.append(now)


def is_owner(sender_id, owner_id) -> bool:
    """Управлять может только владелец — и только если он вообще задан.

    Пустой AMELIA_OWNER_ID в обычном чате означает «слушать всех»; для
    управляющих команд это недопустимо, поэтому пустота здесь — отказ.
    """
    owner = str(owner_id or "").strip()
    return bool(owner) and str(sender_id).strip() == owner
