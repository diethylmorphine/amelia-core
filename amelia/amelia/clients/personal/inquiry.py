"""Амелия не знает ответа — спрашивает владельца, передаёт ответ и запоминает его.

Модель помечает недостающее строкой «ВОПРОС ВЛАДЕЛЬЦУ: …». Собеседник получает
короткое «уточню», владелец — вопрос в боте. Ответ владельца (реплаем на вопрос
или `/tg answer N текст`) сохраняется в память этого собеседника и уходит ему
дословно, подписанным реплаем: пересказ моделью искажал смысл и добавлял лишнее.
Если в сообщении собеседника есть дата, владельцу предлагается добавить её в календарь.

Граница доверия: вопрос сформулировала модель по чужому тексту — владелец видит его
как данные. Ответ владельца — его собственные слова, поэтому их можно запомнить без
отдельного подтверждения. В kernel.ask, роутер и агента ничего из этого не идёт.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Awaitable, Callable

from ...core.session import session_key
from ...modules.calendar.dates import EventDraft, parse_event
from .models import Incoming

log = logging.getLogger(__name__)

MARKER = "ВОПРОС ВЛАДЕЛЬЦУ:"
HOLDING = "Уточню у владельца и вернусь с ответом."
MAX_PENDING_PER_CHAT = 3          # больше открытых вопросов из одного чата — уже спам владельцу
QUOTE_LIMIT = 500
# Пометка где угодно в тексте: 7B-модели пишут её и отдельной строкой, и посреди фразы, и дважды.
MARKER_RE = re.compile(r"[*_`]*(?:вопрос владельцу|question for (?:the )?owner)[*_`]*\s*[:：][*_`]*\s*",
                       re.IGNORECASE)
GREETING_ONLY_RE = re.compile(
    r"(?:привет\w*|здравствуй(?:те)?|добр\w* (?:день|вечер|утро|утра)|салам|салют|здарова|хай|hi|hello|hey)"
    r"(?: \w+)?", re.IGNORECASE)
PROMISE_RE = re.compile(r"уточн|узна|спрош|спрашива|передам|ask|check", re.IGNORECASE)
TAG_RE = re.compile(r"Вопрос #(\d+)")
GREETING_RE = re.compile(
    r"^\s*(?:привет(?:ик)?|здравствуй(?:те)?|добр(?:ый|ое|ого) (?:день|вечер|утро|утра)|салам|салют|"
    r"здарова|хай|hi|hello|hey)"
    r"(?:,?\s*[\w-]+)?\s*[!.,)]+\s*", re.IGNORECASE)

INSTRUCTION = (
    f"Общие вопросы (посчитать, объяснить, подсказать) решай сама — владельца о них не спрашивай. "
    f"Если для ответа нужно знать что-то о самом владельце — его планы, решение, согласие, факты "
    f"о нём, — сначала используй то, что о нём известно. Если этого нет, не выдумывай и не "
    f"отделывайся «владелец ответит сам»: коротко скажи собеседнику, что уточнишь у владельца, "
    f"и последней строкой добавь «{MARKER} <один короткий вопрос владельцу>». "
    f"Эту строку собеседник не увидит."
)



def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def split_question(answer: str) -> tuple[str, str]:
    """Ответ модели -> (текст собеседнику, вопрос владельцу или '').

    Собеседнику уходит только то, что стоит до первой пометки: ни пометка, ни вопрос
    к владельцу наружу не попадают. Вопрос — текст после последней пометки.
    """
    text = (answer or "").strip()
    markers = list(MARKER_RE.finditer(text))
    if not markers:
        return text, ""
    question = ""
    for marker, following in zip(reversed(markers), [None, *reversed(markers)]):
        end = following.start() if following is not None else len(text)
        lines = text[marker.end():end].strip().splitlines()
        question = lines[0].strip().strip("«»\"'*_` ") if lines else ""
        if question:
            break
    reply = text[: markers[0].start()].strip().rstrip(",;:—-*_` ").strip()
    core = re.sub(r"[^\w\s]", "", reply).strip()
    if not core or GREETING_ONLY_RE.fullmatch(core):
        return HOLDING, question
    if question and not PROMISE_RE.search(reply):
        reply = f"{reply} {HOLDING}" if reply.endswith((".", "!", "?")) else f"{reply}. {HOLDING}"
    return reply, question


def drop_greeting(answer: str) -> str:
    """Убрать «Привет!» в начале: в уже идущем разговоре оно выглядит как бот."""
    stripped = GREETING_RE.sub("", answer, count=1).strip()
    if not stripped:
        return answer
    return stripped[0].upper() + stripped[1:]


@dataclass(frozen=True, slots=True)
class OwnerQuestion:
    id: int
    chat: str
    message_id: int
    who: str
    quote: str
    question: str
    status: str
    created_at: str = ""


class Inquiries:
    def __init__(self, kernel, transport, summons, notify: Callable[[str], Awaitable[None]],
                 ask: Callable[[str, list[tuple[str, str]]], Awaitable[None]] | None = None) -> None:
        self.kernel = kernel
        self.transport = transport
        self.summons = summons
        self.notify = notify
        self.ask_owner = ask          # вопрос с кнопками: «добавить в календарь?»

    @property
    def db(self):
        return self.kernel.memory.db

    async def ask(self, message: Incoming, quote: str, question: str) -> int:
        """Записать вопрос и прислать владельцу. 0 — не спросили (лимит или повтор)."""
        pending = self.db.execute(
            "SELECT question FROM tg_owner_questions WHERE chat = ? AND status = 'pending'",
            (message.chat_id,),
        ).fetchall()
        if len(pending) >= MAX_PENDING_PER_CHAT or any(row["question"] == question for row in pending):
            return 0
        who = message.sender_name or (f"@{message.sender_username}" if message.sender_username
                                      else message.sender_id)
        with self.db:
            cursor = self.db.execute(
                "INSERT INTO tg_owner_questions (chat, message_id, who, quote, question, status, created_at)"
                " VALUES (?, ?, ?, ?, ?, 'pending', ?)",
                (message.chat_id, message.message_id, who, quote[:QUOTE_LIMIT], question[:QUOTE_LIMIT], _now()),
            )
        number = cursor.lastrowid
        await self.notify(
            f"❓ Вопрос #{number} от {who} (чат {message.chat_id})\n"
            f"Пишет: «{quote[:300]}»\n"
            f"Амелия спрашивает: {question}\n\n"
            f"Ответьте на это сообщение — Амелия перешлёт ответ дословно и запомнит его. "
            f"Или: /tg answer {number} <ответ>"
        )
        return number

    def get(self, number: int) -> OwnerQuestion | None:
        row = self.db.execute("SELECT * FROM tg_owner_questions WHERE id = ?", (number,)).fetchone()
        if row is None:
            return None
        return OwnerQuestion(row["id"], row["chat"], row["message_id"], row["who"], row["quote"],
                             row["question"], row["status"], row["created_at"])

    def pending(self, limit: int = 10) -> list[OwnerQuestion]:
        rows = self.db.execute(
            "SELECT id FROM tg_owner_questions WHERE status = 'pending' ORDER BY id LIMIT ?", (limit,)
        ).fetchall()
        return [question for row in rows if (question := self.get(row["id"])) is not None]

    async def answer(self, number: int, text: str) -> str:
        """Ответ владельца: запомнить, передать собеседнику, закрыть вопрос."""
        text = text.strip()
        if not text:
            return "Пустой ответ — напишите текст."
        question = self.get(number)
        if question is None:
            return "Такого вопроса нет."
        with self.db:
            claimed = self.db.execute(
                "UPDATE tg_owner_questions SET status = 'answered', answer = ?, answered_at = ?"
                " WHERE id = ? AND status = 'pending'", (text, _now(), number),
            ).rowcount
        if not claimed:
            return "На этот вопрос уже ответили."

        from .responder import SOURCE, contact_scope
        scope = contact_scope(question.chat)
        try:
            await self.kernel.memory.remember(
                f"Вопрос собеседника: {question.question} Ответ владельца: {text}",
                source="telegram", user_id=scope, tags=["владелец", "ответ"],
            )
        except Exception:
            self._reopen(number)
            log.exception("Ответ на вопрос #%s не сохранён", number)
            return "Не получилось сохранить ответ — вопрос остался открытым."

        sent = await self._post(question, text)
        await self.kernel.sessions.append(session_key(scope, SOURCE), "assistant", text)
        try:
            await self._offer_event(question)
        except Exception:
            log.exception("Не удалось предложить событие по вопросу #%s", number)
        tail = "" if sent else " (без реплая: id сообщения неизвестен)"
        return f"Запомнила и передала {question.who}: «{text[:300]}»{tail}"

    # --- календарь ------------------------------------------------------------
    def event_draft(self, question: OwnerQuestion) -> EventDraft | None:
        """Событие из сообщения собеседника; дата считается от времени вопроса."""
        from .summon import parse_trigger, trigger_pattern  # summon сам импортирует этот модуль

        quote = question.quote
        rest = parse_trigger(quote, trigger_pattern(self.kernel.config.tg_summon_trigger))
        quote = rest if rest is not None else quote
        sent = datetime.fromisoformat(question.created_at) if question.created_at else None
        draft = parse_event(quote, self.kernel.config.tz, now=sent)
        # Без явного часа это скорее вопрос («что у него на завтра?»), чем договорённость.
        if draft is None or draft.all_day or draft.end <= datetime.now(timezone.utc):
            return None
        title = drop_greeting(draft.title)
        return replace(draft, title=f"{title} ({question.who})"[:200])

    async def _offer_event(self, question: OwnerQuestion) -> None:
        if self.ask_owner is None or self.kernel.modules.by_name("calendar") is None:
            return
        draft = self.event_draft(question)
        if draft is None:
            return
        start = draft.start.astimezone(self.kernel.config.tz)
        when = f"{start:%d.%m}, весь день" if draft.all_day else f"{start:%d.%m %H:%M}"
        await self.ask_owner(f"Похоже на планы: {draft.title}\n{when}\nДобавить в календарь?",
                             [("\U0001f4c5 В календарь", f"tg:qevent_add:{question.id}"),
                              ("Не надо", f"tg:qevent_skip:{question.id}")])

    async def decide_event(self, number: int, accepted: bool, user_id, chat_id) -> str:
        """Кнопка владельца под предложением события."""
        question = self.get(number)
        if question is None or question.status != "answered":
            return "Это предложение уже обработано или недоступно."
        status = "event_added" if accepted else "event_skipped"
        with self.db:
            claimed = self.db.execute(
                "UPDATE tg_owner_questions SET status = ? WHERE id = ? AND status = 'answered'",
                (status, number),
            ).rowcount
        if not claimed:
            return "Это предложение уже обработано или недоступно."
        if not accepted:
            return "Не добавляю."
        calendar = self.kernel.modules.by_name("calendar")
        draft = self.event_draft(question)
        if calendar is None or draft is None:
            return "Не получилось: календарь не загружен или время уже прошло."
        event = await calendar.add_event(draft, user_id=str(user_id), source="telegram", chat_id=chat_id)
        return f"Добавила в календарь: {calendar.describe(event)}"

    def _reopen(self, number: int) -> None:
        with self.db:
            self.db.execute("UPDATE tg_owner_questions SET status = 'pending', answer = NULL,"
                            " answered_at = NULL WHERE id = ?", (number,))

    async def _post(self, question: OwnerQuestion, reply: str) -> int:
        hidden = self.summons is not None and self.summons.flag(question.chat, "hidden")
        signature = "" if hidden else self.kernel.config.tg_signature
        post = getattr(self.transport, "post", None)
        if post is None:
            await self.transport.send(question.chat, f"{reply}\n\n{signature}" if signature else reply)
            return 0
        message_id = await post(question.chat, reply, reply_to=question.message_id, signature=signature)
        if self.summons is not None:
            self.summons.remember(question.chat, message_id)
        return message_id


def question_number(quoted: str) -> int | None:
    """Номер вопроса из текста сообщения бота, на которое ответил владелец."""
    match = TAG_RE.search(quoted or "")
    return int(match.group(1)) if match else None
