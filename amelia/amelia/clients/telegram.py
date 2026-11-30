"""Телеграм-клиент на aiogram. Зависимость импортируется лениво.

Установка: pip install -e ".[telegram]"
"""

from __future__ import annotations

import asyncio
import logging

from ..core.context import Request
from .base import Client
from .personal import PersonalSuite

log = logging.getLogger(__name__)

# Как часто дописывать сообщение при потоковой генерации.
STREAM_EDIT_INTERVAL = 1.0


class TelegramClient(Client):
    name = "telegram"

    async def run(self) -> None:
        try:
            from aiogram import Bot, Dispatcher
            from aiogram.types import (
                CallbackQuery,
                InlineKeyboardButton,
                InlineKeyboardMarkup,
                Message,
            )
        except ImportError as exc:
            raise SystemExit('Нужен aiogram: pip install -e ".[telegram]"') from exc

        token = self.kernel.config.bot_token
        if not token:
            raise SystemExit("Не задан AMELIA_BOT_TOKEN в .env")

        owner = str(self.kernel.config.owner_id or "")
        bot = Bot(token)
        dispatcher = Dispatcher()

        async def notify(text: str) -> None:
            """Эскалации и дайджесты личного аккаунта — владельцу в чат с ботом.

            Ошибку отправки не глотаем: дайджест по ней понимает, что курсор
            двигать нельзя, а вызывающие стороны сами пишут её в лог.
            """
            if owner and text:
                await bot.send_message(owner, text)

        async def ask(text: str, buttons: list[tuple[str, str]]) -> None:
            """Вопрос владельцу с кнопками: новые чаты, факты из переписки."""
            if not owner:
                return
            markup = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text=label, callback_data=data) for label, data in buttons
            ]])
            await bot.send_message(owner, text, reply_markup=markup)

        personal = PersonalSuite(self.kernel, notify, ask=ask)

        @dispatcher.callback_query()
        async def on_callback(query: CallbackQuery) -> None:
            chat_id = query.message.chat.id if query.message else None
            answer = await personal.handle_callback(
                str(query.from_user.id), query.data or "", chat_id=chat_id
            )
            await query.answer((answer or "")[:200])
            if not answer:
                return
            # Старое сообщение может прийти как InaccessibleMessage — без text и answer.
            original = getattr(query.message, "text", None)
            try:
                # Кнопки убираем, решение дописываем: второй раз не нажать.
                await query.message.edit_text(f"{original or ''}\n\n→ {answer}")
            except Exception:
                await bot.send_message(owner or query.from_user.id, answer)

        @dispatcher.message()
        async def on_message(message: Message) -> None:
            if message.from_user is None or message.from_user.is_bot:
                return
            user_id = str(message.from_user.id)
            if owner and user_id != owner:
                return  # приватный ассистент: чужих не слушаем
            if _is_forwarded(message):
                # Отправитель — владелец, но слова чужие: ни команд, ни ядра.
                await message.answer(FORWARD_REFUSAL)
                return

            # Реплай на вопрос Амелии «❓ Вопрос #N» — ответ для собеседника, а не запрос к ядру.
            command = await personal.handle_owner_reply(
                user_id, message.text or "", quoted=_quoted(message), chat_id=message.chat.id
            )
            if command is None:
                command = await personal.handle_command(
                    user_id, message.text or "", quoted=_quoted(message), chat_id=message.chat.id
                )
            if command is not None:
                await message.answer(command)
                return

            # Поток: одно сообщение, которое дописывается по мере генерации.
            # Telegram ограничивает частоту правок, поэтому раз в секунду.
            state = {"sent": None, "buffer": "", "at": 0.0}

            async def on_token(piece: str) -> None:
                state["buffer"] += piece
                now = asyncio.get_running_loop().time()
                if now - state["at"] < STREAM_EDIT_INTERVAL:
                    return
                state["at"] = now
                try:
                    if state["sent"] is None:
                        state["sent"] = await message.answer(state["buffer"] + " ▍")
                    else:
                        await state["sent"].edit_text(state["buffer"] + " ▍")
                except Exception:
                    pass  # правка не прошла — не роняем генерацию

            response = await self.kernel.ask(
                Request(
                    text=message.text or "",
                    user_id=user_id,
                    source=self.name,
                    meta={"chat_id": message.chat.id},
                    on_token=on_token,
                )
            )
            if state["sent"] is not None:
                try:
                    await state["sent"].edit_text(response.text)
                    return
                except Exception:
                    return  # текст уже совпадает с последней правкой
            await message.answer(response.text)

        async def deliver(job) -> None:
            """Планировщик разбудил задачу — доставляем её в чат."""
            if job.source != self.name:
                return
            chat_id = job.meta.get("chat_id") or job.user_id
            try:
                await bot.send_message(chat_id, f"\u23f0 {job.payload}")
            except Exception:
                log.exception("Не удалось доставить задачу #%s", job.id)

        self.kernel.bus.on("job.fired", deliver)
        try:
            await personal.start()
        except (Exception, SystemExit) as exc:
            # Личный аккаунт — дополнение: без него бот-пульт обязан работать.
            log.error("Userbot не запущен: %s", exc)
        log.info("Телеграм-клиент запущен")
        try:
            await dispatcher.start_polling(bot)
        finally:
            await personal.stop()
            await bot.session.close()


FORWARD_REFUSAL = (
    "Пересланное из чужого чата не выполняю: это чужие слова, а не ваша команда. "
    "Чтобы сохранить его, ответьте на это сообщение командой /tg note или /tg remind."
)
FORWARD_FIELDS = ("forward_origin", "forward_from", "forward_from_chat",
                  "forward_sender_name", "forward_date")


def _is_forwarded(message) -> bool:
    """Пересланное сообщение: aiogram 3 даёт forward_origin, старые API — forward_*."""
    return any(getattr(message, field, None) for field in FORWARD_FIELDS)


def _quoted(message) -> str:
    """Текст сообщения, на которое ответил владелец, — контекст для /tg note и /tg remind."""
    reply = getattr(message, "reply_to_message", None)
    if reply is None:
        return ""
    return reply.text or reply.caption or ""
