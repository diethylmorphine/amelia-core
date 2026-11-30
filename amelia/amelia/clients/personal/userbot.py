"""MTProto-транспорт личного аккаунта на telethon. Импорт ленивый.

Всё, что знает о telethon, живёт здесь; остальной пакет работает с
Incoming и протоколом Transport, поэтому тестируется без библиотеки.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Awaitable, Callable, Protocol, TypeVar

from .models import Incoming

log = logging.getLogger(__name__)

INSTALL_HINT = 'Нужен telethon: pip install -e ".[telegram]"'
LOGIN_HINT = "Сессия userbot не авторизована: python -m amelia.clients.personal.login"
MAX_FLOOD_WAIT = 120
RECONNECT_ATTEMPTS = 10
RECONNECT_DELAY = 3
ReadResult = TypeVar("ReadResult")


class Transport(Protocol):
    async def send(self, chat_id: str, text: str) -> None: ...
    async def post(
        self, chat_id: str, text: str, *, reply_to: int = 0, signature: str = "",
        still_allowed: Callable[[], bool] | None = None,
    ) -> int: ...
    async def typing(self, chat_id: str, seconds: float) -> None: ...
    async def resolve_chat_id(self, chat: str) -> str: ...
    async def history(
        self, chat: str, after_id: int, limit: int, *, oldest_first: bool = False,
    ) -> list[Incoming]: ...


def peer(ref: str) -> int | str:
    """«-100123» и «42» — числовые id, всё остальное — username."""
    text = str(ref).strip()
    try:
        return int(text)
    except ValueError:
        return text.lstrip("@")


def to_incoming(message, chat=None) -> Incoming | None:
    """Сообщение telethon -> Incoming. Без текста (стикер, фото без подписи) — None."""
    text = (getattr(message, "message", None) or "").strip()
    if not text:
        return None
    sender = getattr(message, "sender", None)
    chat = chat if chat is not None else getattr(message, "chat", None)
    first = getattr(sender, "first_name", "") or ""
    last = getattr(sender, "last_name", "") or ""
    name = " ".join(part for part in (first, last) if part) or getattr(sender, "title", "") or ""
    return Incoming(
        chat_id=str(getattr(message, "chat_id", "") or ""),
        sender_id=str(getattr(message, "sender_id", "") or ""),
        text=text,
        message_id=int(getattr(message, "id", 0) or 0),
        sender_username=(getattr(sender, "username", "") or "").lower(),
        sender_name=name,
        chat_title=getattr(chat, "title", "") or "",
        is_private=bool(getattr(message, "is_private", False)),
        is_outgoing=bool(getattr(message, "out", False)),
        sender_is_bot=bool(getattr(sender, "bot", False)),
        sent_at=getattr(message, "date", None),
        reply_to_id=int(getattr(message, "reply_to_msg_id", 0) or 0),
        chat_is_bot=bool(getattr(chat, "bot", False)),
        is_forwarded=getattr(message, "fwd_from", None) is not None,
    )


def utf16_len(text: str) -> int:
    """Telegram меряет смещения разметки в кодовых единицах UTF-16."""
    return len(text.encode("utf-16-le")) // 2


def signed(text: str, signature: str) -> tuple[str, int, int]:
    """Текст с подписью в конце и позиция подписи для блока кода: (текст, смещение, длина)."""
    if not signature:
        return text, 0, 0
    head = text + "\n\n" if text else ""
    return head + signature, utf16_len(head), utf16_len(signature)


class TelethonUserbot:
    def __init__(self, config) -> None:
        self.config = config
        self.client = None

    async def start(self, on_message: Callable[[Incoming], Awaitable[None]]) -> None:
        try:
            from telethon import TelegramClient, events
        except ImportError as exc:
            raise SystemExit(INSTALL_HINT) from exc
        config = self.config
        if not config.tg_api_id or not config.tg_api_hash:
            raise SystemExit("Не заданы AMELIA_TG_API_ID и AMELIA_TG_API_HASH (my.telegram.org)")

        config.tg_session_path.parent.mkdir(parents=True, exist_ok=True)
        self.client = TelegramClient(
            str(config.tg_session_path), config.tg_api_id, config.tg_api_hash,
            auto_reconnect=True, connection_retries=RECONNECT_ATTEMPTS, retry_delay=RECONNECT_DELAY,
            flood_sleep_threshold=0,
        )
        await self.client.connect()
        # Вход по коду интерактивный, а служба живёт без stdin — входим заранее.
        if not await self.client.is_user_authorized():
            await self.client.disconnect()
            raise SystemExit(LOGIN_HINT)

        # Исходящие тоже нужны: «<3 Amelia» владелец пишет со своего аккаунта.
        # Автоответчик свои сообщения отбрасывает сам (политика, «self»).
        @self.client.on(events.NewMessage())
        async def _handler(event) -> None:
            try:
                await event.get_sender()
                incoming = to_incoming(event.message, await event.get_chat())
                if incoming is not None:
                    await on_message(incoming)
            except Exception:
                log.exception("Обработка входящего в личном аккаунте упала")

        log.info("Userbot подключён")

    async def stop(self) -> None:
        if self.client is not None:
            await self.client.disconnect()
            self.client = None

    async def send(self, chat_id: str, text: str) -> None:
        await self.send_guarded(chat_id, text)

    async def send_guarded(
        self, chat_id: str, text: str, *, still_allowed: Callable[[], bool] | None = None,
    ) -> bool:
        """Отправить ответ с проверкой разрешения после ожидания FloodWait."""
        from telethon.errors import FloodWaitError

        client = self.client
        target = peer(chat_id)
        try:
            await client.send_message(target, text)
        except FloodWaitError as exc:
            # Нельзя повторять раньше указанного Telegram срока.
            if exc.seconds > MAX_FLOOD_WAIT:
                raise
            await asyncio.sleep(exc.seconds)
            if self.client is not client:
                raise ConnectionError("Userbot остановлен во время FloodWait") from exc
            if still_allowed is not None and not still_allowed():
                return False
            await client.send_message(target, text)
        return True

    async def post(
        self, chat_id: str, text: str, *, reply_to: int = 0, signature: str = "",
        still_allowed: Callable[[], bool] | None = None,
    ) -> int:
        """Сообщение от имени Амелии: подпись блоком кода, ответом на reply_to.

        Возвращает id отправленного сообщения — по нему узнают реплаи к Амелии;
        0 — отправка отменена после FloodWait.
        """
        from telethon.errors import FloodWaitError
        from telethon.extensions import markdown
        from telethon.tl.types import MessageEntityPre

        body, entities = markdown.parse(text)
        full, offset, length = signed(body, signature)
        if length:
            entities = [*entities, MessageEntityPre(offset=offset, length=length, language="")]
        options = {"formatting_entities": entities or None, "parse_mode": None}
        if reply_to:
            options["reply_to"] = reply_to

        client = self.client
        target = peer(chat_id)
        try:
            sent = await client.send_message(target, full, **options)
        except FloodWaitError as exc:
            if exc.seconds > MAX_FLOOD_WAIT:
                raise
            await asyncio.sleep(exc.seconds)
            if self.client is not client:
                raise ConnectionError("Userbot остановлен во время FloodWait") from exc
            if still_allowed is not None and not still_allowed():
                return 0
            sent = await client.send_message(target, full, **options)
        return int(getattr(sent, "id", 0) or 0)

    async def typing(self, chat_id: str, seconds: float) -> None:
        if seconds <= 0:
            return
        async with self.client.action(peer(chat_id), "typing"):
            await asyncio.sleep(seconds)

    async def resolve_chat_id(self, chat: str) -> str:
        async def resolve(client) -> str:
            entity = await client.get_entity(peer(chat))
            return str(await client.get_peer_id(entity))

        return await self._retry_read(resolve)

    async def get_message(self, chat: str, message_id: int) -> Incoming | None:
        """Одно сообщение по id — например, старое, на которое владелец сделал реплай."""
        async def read(client) -> Incoming | None:
            entity = await client.get_entity(peer(chat))
            message = await client.get_messages(entity, ids=message_id)
            return to_incoming(message, entity) if message is not None else None

        return await self._retry_read(read)

    async def history(
        self, chat: str, after_id: int, limit: int, *, oldest_first: bool = False,
    ) -> list[Incoming]:
        """Выбрать до limit текстовых сообщений в хронологическом порядке."""
        if limit <= 0:
            return []

        async def read(client) -> list[Incoming]:
            entity = await client.get_entity(peer(chat))
            found: list[Incoming] = []
            async for message in client.iter_messages(entity, min_id=after_id, reverse=oldest_first):
                incoming = to_incoming(message, entity)
                if incoming is not None:
                    found.append(incoming)
                    if len(found) == limit:
                        break
            if not oldest_first:
                found.reverse()
            return found

        return await self._retry_read(read)

    async def _retry_read(self, read: Callable[..., Awaitable[ReadResult]]) -> ReadResult:
        client = self.client
        try:
            return await read(client)
        except Exception as exc:
            from telethon.errors import FloodWaitError

            if not isinstance(exc, FloodWaitError) or exc.seconds > MAX_FLOOD_WAIT:
                raise
            await asyncio.sleep(exc.seconds)
            if self.client is not client:
                raise ConnectionError("Userbot остановлен во время FloodWait") from exc
            return await read(client)
