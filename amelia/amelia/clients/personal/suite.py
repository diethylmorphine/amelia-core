"""Сборка личного Telegram: userbot + автоответчик + дайджест + команды владельца.

Бот остаётся пультом владельца, userbot — его глазами и голосом в личном
аккаунте. Команды /tg принимаются только из чата с ботом и только от
AMELIA_OWNER_ID; команды идут прямо в модули notes, remind и actions,
минуя роутер: пересланный чужой текст не выбирает намерение и
не может дотянуться до Кузницы.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import asdict, fields, replace
from datetime import datetime, timedelta, timezone
from typing import Awaitable, Callable
from uuid import uuid4

from ...core.context import Request
from ...core.llm.roles import model_status
from ...core.logic.intents import Intent
from ...modules.calendar.dates import EventDraft, parse_event
from .acl import ALLOWED, DENIED, ChatRegistry
from .digest import DIGEST_KIND, ChatScanner
from .inquiry import Inquiries, question_number
from .models import ASK, Incoming
from .policy import ReplyPolicy, is_owner
from .questions import ACCEPTED, REJECTED, QuestionStore
from .responder import MAX_INPUT, AutoResponder, contact_scope
from .summon import Summoner, SummonStore
from .timeline import ChatParser
from .userbot import TelethonUserbot, peer

log = logging.getLogger(__name__)

COMMAND = "/tg"
CALLBACK_PREFIX = "tg:"        # данные кнопки «tg:allow:100» == команда «/tg allow 100»
FIRST_DIGEST_DELAY = timedelta(minutes=5)
QUOTE_LIMIT = 500
QUESTIONS_PER_PAGE = 5
MAX_PENDING_MESSAGES = 10
INCOMING_FIELDS = {field.name for field in fields(Incoming)}

Buttons = list[tuple[str, str]]

HELP = (
    "Личный Telegram:\n"
    "  /tg status — что включено\n"
    "  /tg digest — дайджест прямо сейчас\n"
    "  /tg pause | /tg resume — автоответчик\n"
    "  /tg note [текст] — заметка (ответом на пересланное — вместе с ним)\n"
    "  /tg remind <когда> [текст] — напоминание, тоже можно ответом\n"
    "  /tg event [дата и название] — событие, можно ответом на сообщение\n"
    "  /tg actions | /tg undo — журнал действий и откат последнего\n"
    "  /tg fact <id|@username> <текст> — что автоответчику знать о собеседнике\n"
    "  /tg chats — решения по чатам; /tg allow | /tg deny <чат>\n"
    "  /tg parse <чат> [N] — хроника переписки по дням и эпизодам\n"
    "  /tg questions — факты из переписки, ждущие решения; /tg save | /tg drop <N>\n"
    "  /tg amelia — кто может звать Амелию, скрытые чаты, разрешённые группы\n"
    "  /tg grant | /tg revoke <id|@username> — дать или забрать вызов «<3 Amelia»\n"
    "  /tg hide | /tg unhide <чат> — скрытый режим: Амелия пишет без подписи\n"
    "  /tg group | /tg ungroup <чат> — разрешить Амелию в группе\n"
    "  /tg asks — вопросы Амелии к вам; /tg answer <N> <ответ> (или реплай на вопрос)"
)


class PersonalSuite:
    def __init__(self, kernel, notify: Callable[[str], Awaitable[None]], transport=None,
                 ask: Callable[[str, Buttons], Awaitable[None]] | None = None) -> None:
        self.kernel = kernel
        self.notify = notify
        self._ask = ask
        self.registry = ChatRegistry(kernel)
        self.questions = QuestionStore(kernel)
        config = kernel.config
        if transport is None and config.tg_userbot_enabled:
            if config.owner_id:
                transport = TelethonUserbot(config)
            else:
                # Без владельца некуда слать эскалации и дайджесты, а команды
                # /tg некому разрешить — личный аккаунт не трогаем вовсе.
                log.warning("AMELIA_TG_USERBOT включён, но AMELIA_OWNER_ID пуст — userbot не запускаю")
        self.transport = transport
        self.summons = SummonStore(kernel)
        self.inquiries = (
            Inquiries(kernel, transport, self.summons, notify, ask=self.ask) if transport else None
        )
        self.responder = (
            AutoResponder(kernel, transport, notify,
                          policy=ReplyPolicy(config, registry=self.registry), summons=self.summons,
                          inquiries=self.inquiries)
            if transport else None
        )
        self.scanner = (
            ChatScanner(kernel, transport, notify)
            if transport and config.tg_digest_enabled and config.tg_digest_chats else None
        )
        self.parser = ChatParser(kernel, transport, self.questions) if transport else None
        self.summoner = (
            Summoner(kernel, transport, self.summons, self.responder.policy, notify)
            if transport else None
        )
        if self.summoner is not None:
            self.summoner.inquiries = self.inquiries
        self._active = False
        self._approval_lock = asyncio.Lock()
        self._meeting_lock = asyncio.Lock()
        self._digest_lock = asyncio.Lock()
        self._digest_task: asyncio.Task | None = None
        self._parse_task: asyncio.Task | None = None

    # ------------------------------------------------------------------ #
    async def start(self) -> None:
        if self.transport is None:
            return
        await self.transport.start(self._on_incoming)
        self._active = True
        if self.scanner is not None:
            config = self.kernel.config
            # Шина не умеет отписку: после перезапуска клиента старый
            # обработчик остаётся, но с _active=False ничего не делает.
            self.kernel.bus.on("job.fired", self.on_job)
            job_id = await self.kernel.scheduler.ensure_recurring(
                "дайджест Telegram", datetime.now(timezone.utc) + FIRST_DIGEST_DELAY,
                kind=DIGEST_KIND, every=config.tg_digest_interval,
                user_id=str(config.owner_id or "local"),
            )
            if job_id is None:
                await self.kernel.scheduler.update_recurring_interval(
                    kind=DIGEST_KIND, every=config.tg_digest_interval,
                )

    async def stop(self) -> None:
        self._active = False
        for task in (self._digest_task, self._parse_task):
            if task is not None and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        if self.summoner is not None:
            await self.summoner.close()
        if self.responder is not None:
            await self.responder.close()
        if self.transport is not None:
            await self.transport.stop()

    async def _on_incoming(self, message: Incoming) -> None:
        if not self._active or self.responder is None:
            return
        # Вызов Амелии и реплаи к её сообщениям — её разговор, автоответчик в него не лезет.
        if self.summoner is not None and await self.summoner.on_message(message):
            return
        decision = await self.responder.on_message(message)
        if decision.action == ASK:
            await self._ask_new_chat(message)
        elif decision.reason == "pending":
            self._store_pending_reply(message)

    async def _ask_new_chat(self, message: Incoming) -> None:
        """Первое сообщение из неизвестного чата — спросить владельца один раз."""
        who = message.sender_name or message.sender_id
        if message.sender_username:
            who += f" (@{message.sender_username})"
        if not self.registry.ask_once(message.chat_id, who):
            return
        text = (f"\U0001f4ac Новый чат: {who}, id {message.chat_id}\n"
                f"«{message.text[:300]}»\n\nОтвечать в этом чате?")
        try:
            self._store_pending_reply(message)
            await self.ask(text, [("✅ Разрешить", f"tg:allow:{message.chat_id}"),
                                  ("\U0001f6ab Отказать", f"tg:deny:{message.chat_id}")])
        except Exception:
            # Вопрос не ушёл — снимаем ожидание, иначе чат завис бы навсегда.
            if self.registry.status(message.chat_id) == "pending":
                self._clear_pending_replies(message.chat_id)
                self.registry.forget(message.chat_id)
            raise

    async def ask(self, text: str, buttons: Buttons) -> None:
        """Вопрос владельцу с кнопками. Без кнопок — подсказка командами."""
        if self._ask is not None:
            await self._ask(text, buttons)
            return
        hints = " · ".join(f"{label}: {as_command(data)}" for label, data in buttons)
        await self.notify(f"{text}\n{hints}")

    async def on_job(self, job) -> None:
        """Планировщик разбудил дайджест. Сканирование уводим в фон:
        обработчики шины ждутся по очереди и держали бы тик планировщика."""
        if job.kind != DIGEST_KIND or not self._active or self.scanner is None:
            return
        if self._digest_task is not None and not self._digest_task.done():
            return                              # прошлый проход ещё идёт
        self._digest_task = asyncio.create_task(self.run_digest())

    async def run_digest(self) -> str:
        if self.scanner is None:
            return ""
        async with self._digest_lock:
            try:
                return await self.scanner.scan()
            except Exception:
                log.exception("Дайджест упал")
                return ""

    # ------------------------------------------------------------------ #
    async def handle_command(self, sender_id, text: str, *, quoted: str = "",
                             chat_id=None) -> str | None:
        """Команда владельца из чата с ботом. Не /tg — None, пусть решает ядро."""
        words = text.strip().split(maxsplit=1)
        if not words or words[0].split("@")[0].lower() != COMMAND:
            return None
        if not is_owner(sender_id, self.kernel.config.owner_id):
            return "Управление личным аккаунтом доступно только владельцу (AMELIA_OWNER_ID)."
        if not is_owner(chat_id, self.kernel.config.owner_id):
            return "Команды /tg доступны в личном чате с ботом."

        rest = words[1] if len(words) > 1 else ""
        action, _, args = rest.partition(" ")
        action, args = action.lower(), args.strip()
        quoted = quoted.strip()[:QUOTE_LIMIT]

        if action == "status":
            return self._status()
        if action == "digest":
            return await self._digest_now()
        if action in {"pause", "resume"}:
            return self._toggle(action == "pause")
        if action == "note":
            return await self._note(args, quoted, sender_id, chat_id)
        if action == "remind":
            return await self._remind(args, quoted, sender_id, chat_id)
        if action == "event":
            return await self._event(args, quoted, sender_id, chat_id)
        if action in {"event_add", "event_skip"}:
            return await self._decide_meeting(args, action == "event_add", sender_id, chat_id)
        if action in {"actions", "undo"} and not args:
            module = self.kernel.modules.by_name("actions")
            if module is None:
                return "Модуль действий не загружен."
            intent = Intent.ACTIONS if action == "actions" else Intent.UNDO
            response = await module.handle(self._request("", sender_id, chat_id), intent)
            return response.text
        if action == "fact":
            return await self._fact(args)
        if action in {"allow", "deny"}:
            return await self._decide_chat(args, ALLOWED if action == "allow" else DENIED)
        if action == "chats":
            return self._chats()
        if action == "parse":
            return self._start_parse(args)
        if action == "questions":
            return await self._show_questions()
        if action in {"save", "drop"}:
            return await self._resolve_question(args, ACCEPTED if action == "save" else REJECTED)
        if action in {"qevent_add", "qevent_skip"}:
            if self.inquiries is None or not args.isdecimal() or len(args) > 18:
                return "Это предложение уже обработано или недоступно."
            return await self.inquiries.decide_event(int(args), action == "qevent_add", sender_id, chat_id)
        if action == "answer":
            number, _, answer = args.partition(" ")
            return await self._answer_owner_question(number, answer)
        if action == "asks":
            return self._owner_questions()
        if action == "amelia":
            return self._summon_status()
        if action in {"grant", "revoke"}:
            return await self._grant(args, action == "grant")
        if action in SUMMON_FLAGS:
            return await self._summon_flag(args, *SUMMON_FLAGS[action])
        return HELP

    async def handle_owner_reply(self, sender_id, text: str, *, quoted: str = "",
                                 chat_id=None) -> str | None:
        """Владелец ответил реплаем на вопрос Амелии в боте. Не такой реплай — None."""
        number = question_number(quoted)
        if number is None or not text.strip() or text.lstrip().startswith("/"):
            return None
        owner = self.kernel.config.owner_id
        if not is_owner(sender_id, owner) or not is_owner(chat_id, owner):
            return None
        return await self._answer_owner_question(str(number), text)

    async def _answer_owner_question(self, number: str, answer: str) -> str:
        if self.inquiries is None:
            return "Userbot выключен."
        if not number.isdigit() or not answer.strip():
            return "Формат: /tg answer <N> <ответ> — или ответьте реплаем на вопрос."
        return await self.inquiries.answer(int(number), answer)

    def _owner_questions(self) -> str:
        if self.inquiries is None:
            return "Userbot выключен."
        pending = self.inquiries.pending()
        if not pending:
            return "Открытых вопросов к вам нет."
        lines = [f"  #{q.id} {q.who}: {q.question}" for q in pending]
        return "Амелия ждёт ответа:\n" + "\n".join(lines) + "\n/tg answer <N> <ответ>"

    async def handle_callback(self, sender_id, data: str, *, chat_id=None) -> str | None:
        """Нажатие кнопки — та же команда, с теми же проверками владельца."""
        if not data.startswith(CALLBACK_PREFIX):
            return None
        return await self.handle_command(sender_id, as_command(data), chat_id=chat_id)

    # --- чаты -------------------------------------------------------------
    async def _decide_chat(self, args: str, status: str) -> str:
        if not args:
            return "Какой чат? /tg allow <id|@username> или /tg deny <id|@username>"
        chat, error = await self._resolve_chat_ref(args.split(maxsplit=1)[0])
        if error:
            return error
        async with self._approval_lock:
            self.registry.decide(chat, status)
            if status == DENIED:
                self._clear_pending_replies(chat)
                return f"Чат {chat}: отказ, отвечать не буду."
            pending = self._pending_replies(chat)
            cutoff = datetime.now(timezone.utc) - timedelta(
                seconds=self.kernel.config.tg_replay_max_age,
            )
            fresh = [m for m in pending if m.sent_at is None or m.sent_at >= cutoff]
            if fresh and not self._active:
                return f"Чат {chat} разрешён. Повтори /tg allow {chat}, когда userbot подключится."
            for message in fresh:
                await self._on_incoming(message)
            self._clear_pending_replies(chat)
            if pending and not fresh:
                return f"Чат {chat} разрешён. Старые сообщения оставлены без ответа."
            return f"Чат {chat} разрешён — буду отвечать."

    def _pending_replies(self, chat: str) -> list[Incoming]:
        db = self.kernel.memory.db
        row = db.execute("SELECT message FROM tg_pending_replies WHERE chat = ?", (chat,)).fetchone()
        if row is None:
            return []
        payloads = json.loads(row["message"])
        if isinstance(payloads, dict):
            payloads = [payloads]
        found = []
        for stored in payloads:
            payload = {key: value for key, value in stored.items() if key in INCOMING_FIELDS}
            if payload.get("sent_at") is not None:
                stamp = datetime.fromisoformat(payload["sent_at"])
                payload["sent_at"] = stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)
            found.append(Incoming(**payload))
        return found

    def _store_pending_reply(self, message: Incoming) -> None:
        messages = self._pending_replies(message.chat_id)
        messages.append(replace(message, sent_at=message.sent_at or datetime.now(timezone.utc)))
        payloads = []
        remaining = MAX_INPUT
        for queued in reversed(messages[-MAX_PENDING_MESSAGES:]):
            if remaining <= 0:
                break
            payload = asdict(queued)
            payload["text"] = queued.text[-remaining:]
            payload["sent_at"] = queued.sent_at.isoformat() if queued.sent_at is not None else None
            remaining -= len(payload["text"]) + 1
            payloads.append(payload)
        db = self.kernel.memory.db
        with db:
            db.execute(
                "INSERT INTO tg_pending_replies (chat, message) VALUES (?, ?)"
                " ON CONFLICT(chat) DO UPDATE SET message=excluded.message",
                (message.chat_id, json.dumps(payloads[::-1], ensure_ascii=False)),
            )

    def _clear_pending_replies(self, chat: str) -> None:
        db = self.kernel.memory.db
        with db:
            db.execute("DELETE FROM tg_pending_replies WHERE chat = ?", (chat,))

    def _chats(self) -> str:
        rows = self.registry.listing()
        if not rows:
            return "Решений по чатам пока нет."
        marks = {"allowed": "✅", "denied": "\U0001f6ab", "pending": "⏳"}
        lines = [f"  {marks.get(row['status'], '?')} {row['chat']} {row['title']}".rstrip()
                 for row in rows]
        return "Чаты:\n" + "\n".join(lines)

    # --- хроника и вопросы ------------------------------------------------
    def _start_parse(self, args: str) -> str:
        if self.parser is None:
            return "Userbot выключен — читать переписку нечем."
        parts = args.split()
        if not parts:
            return "Какой чат разобрать? /tg parse <id чата> [сколько сообщений]"
        if self._parse_task is not None and not self._parse_task.done():
            return "Уже разбираю другую переписку — дождись хроники."
        chat = parts[0].lstrip("@").lower()
        limit = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else None
        # Длинная переписка — десятки вызовов модели: в фон, итог придёт сообщением.
        self._parse_task = asyncio.create_task(self._parse(chat, limit))
        return f"Разбираю переписку {chat}… Хроника придёт отдельным сообщением."

    async def _parse(self, chat: str, limit: int | None) -> None:
        try:
            result = await self.parser.parse(chat, limit)
        except Exception as exc:
            log.exception("Разбор переписки %s упал", chat)
            await self.notify(f"Не получилось разобрать переписку {chat}: {type(exc).__name__}")
            return
        for block in result.blocks:
            await self.notify(block)
        if result.questions:
            await self.notify(f"Новых вопросов о фактах: {result.questions} — /tg questions")
        for episode_id, draft in result.meetings:
            await self._ask_meeting(episode_id, draft)

    async def _ask_meeting(self, episode_id: int, draft: EventDraft) -> None:
        if self.kernel.modules.by_name("calendar") is None:
            return
        db = self.kernel.memory.db
        with db:
            db.execute(
                "INSERT OR IGNORE INTO tg_meeting_proposals"
                " (episode_id, uid, title, starts_at, ends_at, all_day) VALUES (?, ?, ?, ?, ?, ?)",
                (episode_id, f"{uuid4()}@amelia", draft.title[:200], draft.start.isoformat(),
                 draft.end.isoformat(), int(draft.all_day)),
            )
        row = db.execute(
            "SELECT * FROM tg_meeting_proposals WHERE episode_id = ? AND status = 'pending'",
            (episode_id,),
        ).fetchone()
        if row is None:
            return
        start = datetime.fromisoformat(row["starts_at"]).astimezone(self.kernel.config.tz)
        end = datetime.fromisoformat(row["ends_at"]).astimezone(self.kernel.config.tz)
        when = f"{start:%d.%m.%Y}, весь день" if row["all_day"] else (
            f"{start:%d.%m.%Y %H:%M} – {end:%d.%m.%Y %H:%M}"
        )
        await self.ask(f"Встреча из хроники: {row['title']}\n{when}",
                       [("В календарь", f"tg:event_add:{episode_id}"),
                        ("Не надо", f"tg:event_skip:{episode_id}")])

    async def _decide_meeting(self, args: str, accepted: bool, sender_id, chat_id) -> str:
        if len(args) > 18 or not args.isascii() or not args.isdecimal():
            return "Не удалось найти предложение о встрече."
        async with self._meeting_lock:
            db = self.kernel.memory.db
            row = db.execute("SELECT * FROM tg_meeting_proposals WHERE episode_id = ?",
                             (int(args),)).fetchone()
            if row is None or row["status"] != "pending":
                return "Это предложение уже обработано или недоступно."
            if accepted:
                draft = EventDraft(
                    row["title"], datetime.fromisoformat(row["starts_at"]),
                    datetime.fromisoformat(row["ends_at"]), all_day=bool(row["all_day"]),
                    uid=row["uid"],
                )
                if draft.end <= datetime.now(timezone.utc):
                    with db:
                        db.execute("UPDATE tg_meeting_proposals SET status = 'expired' WHERE episode_id = ?",
                                   (row["episode_id"],))
                    return "Время этой встречи уже прошло."
                calendar = self.kernel.modules.by_name("calendar")
                if calendar is None:
                    return "Модуль календаря не загружен."
                event = await calendar.add_event(
                    draft, user_id=str(sender_id), source="telegram", chat_id=chat_id,
                )
                answer = f"Добавила в календарь: {calendar.describe(event)}"
            else:
                answer = "Встречу пропустила."
            with db:
                db.execute("UPDATE tg_meeting_proposals SET status = ? WHERE episode_id = ?",
                           ("accepted" if accepted else "rejected", row["episode_id"]))
            return answer

    async def _show_questions(self) -> str:
        total = self.questions.count_pending()
        if not total:
            return "Вопросов нет."
        for question in self.questions.pending(QUESTIONS_PER_PAGE):
            await self.ask(question.prompt(), [("\U0001f4be Сохранить", f"tg:save:{question.id}"),
                                               ("✖️ Отклонить", f"tg:drop:{question.id}")])
        shown = min(total, QUESTIONS_PER_PAGE)
        return f"Вопросов в списке: {total}" + (f", показала {shown}." if total > shown else ".")

    async def _resolve_question(self, args: str, status: str) -> str:
        if not args.strip().isdigit():
            return "Какой вопрос? /tg save <N> или /tg drop <N>"
        question = self.questions.get(int(args.strip()))
        if question is None:
            return "Такого вопроса нет."
        if not self.questions.resolve(question.id, status):
            return "Этот вопрос уже решён."
        if status == REJECTED:
            return f"Отклонила: {question.fact}"
        # Вопрос закрыт до записи, чтобы двойное нажатие не сохранило дважды;
        # упала запись — возвращаем его в список, а не теряем факт молча.
        try:
            memory_id = await self.kernel.memory.remember(
                question.memory_text(), source="telegram", user_id=contact_scope(question.chat),
                tags=["факт", "контакт"],
            )
        except Exception:
            self.questions.reopen(question.id)
            log.exception("Факт #%s не сохранён", question.id)
            return "Не получилось сохранить факт — вопрос остался в списке."
        return f"Сохранила в факты (#{memory_id}): {question.fact}"

    def _status(self) -> str:
        config = self.kernel.config
        if self.transport is None:
            return f"Userbot выключен (AMELIA_TG_USERBOT=false).\n{model_status(config)}"
        state = "на паузе" if self.responder.paused else "работает"
        lines = [
            f"Userbot: {'подключён' if self._active else 'не подключён'}",
            f"Автоответчик: {state}, ответов за час {self.responder.policy.replies_last_hour()}"
            f"/{config.tg_max_replies_per_hour}",
            f"Белый список: {', '.join(config.tg_whitelist) or '—'}"
            + (" (только он)" if config.tg_whitelist_only else ""),
            f"Дайджест: {', '.join(config.tg_digest_chats) if self.scanner else 'выключен'}",
            model_status(config),
        ]
        return "\n".join(lines)

    async def _digest_now(self) -> str:
        if self.scanner is None:
            return "Дайджест выключен: AMELIA_TG_DIGEST и AMELIA_TG_DIGEST_CHATS."
        delivered = await self.run_digest()
        return "Дайджест отправлен." if delivered else "Нового и важного в чатах нет."

    def _toggle(self, pause: bool) -> str:
        if self.responder is None:
            return "Userbot выключен."
        # Пауза глушит и автоматические ответы Амелии; вызов владельцем работает всегда.
        if self.summoner is not None:
            self.summoner.paused = pause
        if not pause and not self.kernel.config.tg_autoreply_enabled:
            return "Автоответчик запрещён в настройках (AMELIA_TG_AUTOREPLY=false)."
        self.responder.paused = pause
        return "Автоответчик на паузе." if pause else "Автоответчик снова отвечает."

    def _request(self, text: str, sender_id, chat_id) -> Request:
        return Request(text=text, user_id=str(sender_id), source="telegram",
                       meta={"chat_id": chat_id})

    async def _note(self, args: str, quoted: str, sender_id, chat_id) -> str:
        body = " — ".join(part for part in (args, f"«{quoted}»" if quoted else "") if part)
        if not body:
            return "Что записать? /tg note текст, или ответом на сообщение."
        module = self.kernel.modules.by_name("notes")
        if module is None:
            return "Модуль заметок не загружен."
        response = await module.handle(
            self._request(f"запомни {body} #telegram", sender_id, chat_id), Intent.NOTE
        )
        return response.text

    async def _remind(self, args: str, quoted: str, sender_id, chat_id) -> str:
        if not args:
            return "Когда напомнить? /tg remind через 2 часа ответить"
        module = self.kernel.modules.by_name("remind")
        if module is None:
            return "Модуль напоминаний не загружен."
        payload = f"{args} — «{quoted}»" if quoted else args
        response = await module.handle(
            self._request(f"напомни {payload}", sender_id, chat_id), Intent.REMIND
        )
        return response.text

    async def _event(self, args: str, quoted: str, sender_id, chat_id) -> str:
        calendar = self.kernel.modules.by_name("calendar")
        if calendar is None:
            return "Модуль календаря не загружен."
        draft = parse_event(" — ".join(part for part in (args, quoted) if part), self.kernel.config.tz)
        if draft is None:
            return "Укажи дату и название. Например: /tg event завтра в 15 встреча"
        event = await calendar.add_event(draft, user_id=str(sender_id), source="telegram", chat_id=chat_id)
        return f"Добавила в календарь: {calendar.describe(event)}"

    async def _fact(self, args: str) -> str:
        ref, _, fact = args.partition(" ")
        if not ref or not fact.strip():
            return "Формат: /tg fact <id чата или @username> <что знать о собеседнике>"
        chat, error = await self._resolve_chat_ref(ref)
        if error:
            return error
        memory_id = await self.kernel.memory.remember(
            fact.strip(), source="telegram", user_id=contact_scope(chat), tags=["контакт"],
        )
        return f"Запомнила для {chat} (#{memory_id})."

    # --- «<3 Amelia» --------------------------------------------------------
    async def _grant(self, args: str, grant: bool) -> str:
        if not args:
            return "Кому? /tg grant <id|@username> или /tg revoke <id|@username>"
        ref = args.split(maxsplit=1)[0]
        user, error = await self._resolve_chat_ref(ref)
        if error:
            return error
        if is_owner(user, self.kernel.config.owner_id):
            return "Владелец зовёт Амелию и так."
        trigger = self.kernel.config.tg_summon_trigger
        if grant:
            self.summons.grant(user, ref if not ref.lstrip("-").isdigit() else "")
            return f"{user}: теперь может звать Амелию «{trigger}» в переписке с тобой."
        if self.summons.revoke(user):
            return f"{user}: доступ к «{trigger}» забран."
        return f"У {user} доступа к «{trigger}» не было."

    async def _summon_flag(self, args: str, flag: str, value: bool) -> str:
        if not args:
            return "Какой чат? Укажи ID чата или @username."
        chat, error = await self._resolve_chat_ref(args.split(maxsplit=1)[0])
        if error:
            return error
        self.summons.set_flag(chat, flag, value)
        if flag == "hidden":
            return (f"Чат {chat}: скрытый режим, Амелия пишет без подписи." if value
                    else f"Чат {chat}: Амелия снова подписывается.")
        return (f"Группа {chat}: Амелию можно звать." if value
                else f"Группа {chat}: Амелия здесь больше не отвечает.")

    def _summon_status(self) -> str:
        grants = self.summons.grants()
        people = ", ".join(f"{row['user_id']} {row['title']}".rstrip() for row in grants) or "—"
        hidden = ", ".join(self.summons.chats("hidden")) or "—"
        groups = ", ".join(self.summons.chats("group_allowed")) or "—"
        state = "на паузе" if self.summoner is not None and self.summoner.paused else "работает"
        return (f"«{self.kernel.config.tg_summon_trigger}»: {state}\n"
                f"Могут звать: {people}\n"
                f"Скрытый режим: {hidden}\n"
                f"Разрешённые группы: {groups}")

    async def _resolve_chat_ref(self, ref: str) -> tuple[str, str]:
        target = peer(ref.lower())
        if isinstance(target, int):
            return str(target), ""
        if not target:
            return "", "Укажи ID чата или @username."
        resolve_chat_id = getattr(self.transport, "resolve_chat_id", None)
        if not self._active or resolve_chat_id is None:
            return "", "Для поиска по @username нужен подключённый userbot. Можно указать ID чата."
        try:
            return await resolve_chat_id(target), ""
        except Exception:
            log.exception("Не удалось найти чат Telegram %s", target)
            return "", f"Не удалось найти чат @{target}. Проверь имя или укажи ID чата."


SUMMON_FLAGS = {
    "hide": ("hidden", True), "unhide": ("hidden", False),
    "group": ("group_allowed", True), "ungroup": ("group_allowed", False),
}


def as_command(data: str) -> str:
    """«tg:allow:100» -> «/tg allow 100»."""
    return f"{COMMAND} " + " ".join(data[len(CALLBACK_PREFIX):].split(":"))
