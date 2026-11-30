"""Календарь: события с длительностью, напоминание перед началом, обмен через .ics.

Живёт локально, в той же SQLite. С внешними календарями говорит стандартным
iCalendar: «экспорт календаря» пишет файл для Google/Outlook/Apple/Яндекса,
«импорт календаря <файл|ссылка>» читает их выгрузку или секретный iCal-адрес.
Напоминания идут обычными задачами планировщика, поэтому доходят в тот же
клиент (консоль или Telegram), откуда событие создано.
"""

from __future__ import annotations

import asyncio
import logging
import re
import urllib.request
from dataclasses import replace
from datetime import datetime, time, timedelta, timezone
from pathlib import Path

from ...core.agent import Tool, ToolResult
from ...core.context import Request, Response
from ...core.logic.intents import Intent
from ...core.logic.rules import strip_trigger
from ...core.module import Module
from . import ics
from .dates import EventDraft, nominative, parse_event
from .store import CalendarStore, Event

log = logging.getLogger(__name__)

WEEKDAYS = ("пн", "вт", "ср", "чт", "пт", "сб", "вс")
MAX_IMPORT_BYTES = 2 * 1024 * 1024
FETCH_TIMEOUT = 15.0
LIST_LIMIT = 15
ALL_DAY_REMIND_HOUR = 9
HINT = ("Не разобрала дату. Примеры: «добавь в календарь встречу с Аней завтра в 15 на 2 часа», "
        "«запланируй ужин 25.12 в 19:00», «событие: отпуск 5 января весь день».")


class CalendarModule(Module):
    name = "calendar"
    description = "Календарь: события, напоминания перед ними, экспорт и импорт .ics"
    intents = (Intent.CAL_ADD, Intent.CAL_LIST, Intent.CAL_CANCEL, Intent.CAL_EXPORT, Intent.CAL_IMPORT)
    priority = 14

    async def setup(self, kernel) -> None:
        await super().setup(kernel)
        self.store = CalendarStore(kernel)
        self.sync = None
        if kernel.config.calendar_ical_urls or kernel.config.calendar_caldav_url:
            from .sync import CalendarSync

            self.sync = CalendarSync(self)
            await self.sync.start()

    async def teardown(self) -> None:
        if self.sync is not None:
            await self.sync.stop()
        await super().teardown()

    # --- публичный контракт (T14 /tg event, T15 синхронизация) --------------
    async def add_event(self, draft: EventDraft, *, user_id: str = "local", source: str = "cli",
                        chat_id=None, origin: str = "local") -> Event:
        event, changed = self.store.save(draft, user_id=user_id, origin=origin, source=source,
                                         chat_id=str(chat_id) if chat_id is not None else None)
        if changed:
            event = await self._reschedule(event)
        self.export()
        return event

    async def delete_event(self, event_id: int, user_id: str | None = None) -> Event | None:
        event = self.store.get(event_id, user_id)
        if event is None:
            return None
        if event.job_id:
            await self.kernel.scheduler.cancel(event.job_id)
        self.store.delete(event.id)
        self.export()
        return event

    def export(self) -> Path | None:
        """Переписать .ics целиком. Сбой записи не должен ломать само событие."""
        path = Path(self.kernel.config.calendar_path)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            temp = path.with_suffix(".tmp")
            temp.write_text(ics.dump(self.store.everything(), self.kernel.config.tz), encoding="utf-8",
                            newline="")
            temp.replace(path)
            return path
        except OSError:
            log.exception("Не удалось записать %s", path)
            return None

    async def import_ics(self, text: str, *, user_id: str, source: str, chat_id=None) -> str:
        drafts = ics.load(text, self.kernel.config.tz)
        if not drafts:
            return "В файле нет событий."
        added = updated = 0
        for draft in drafts:
            existing = self.store.by_uid(draft.uid, user_id) if draft.uid is not None else None
            existed = existing is not None and existing.user_id == user_id
            event, changed = self.store.save(draft, user_id=user_id, origin="import", source=source,
                                             chat_id=str(chat_id) if chat_id is not None else None)
            if changed:
                await self._reschedule(event)
                updated += existed
                added += not existed
        self.export()
        repeating = sum(draft.recurring for draft in drafts)
        note = (f"\nПовторяющихся: {repeating} — в календаре ближайшее вхождение, повторный импорт "
                f"сдвинет серию дальше." if repeating else "")
        return (f"Импорт: событий в файле {len(drafts)}, новых {added}, обновлено {updated}, "
                f"без изменений {len(drafts) - added - updated}.{note}")

    # --- команды ----------------------------------------------------------
    async def handle(self, request: Request, intent: str) -> Response:
        if intent == Intent.CAL_LIST:
            return self.reply(self._listing(request), intent)
        if intent == Intent.CAL_CANCEL:
            return await self._cancel(request, intent)
        if intent == Intent.CAL_EXPORT:
            path = self.export()
            text = (f"Календарь выгружен: {path}\nGoogle: Настройки → Импорт и экспорт → Импорт. "
                    f"Outlook/Apple: открыть файл двойным щелчком." if path else
                    "Не получилось записать файл — подробности в логах.")
            return self.reply(text, intent)
        if intent == Intent.CAL_IMPORT:
            return self.reply(await self._import(request), intent)
        return await self._create(request, intent)

    async def _create(self, request: Request, intent: str) -> Response:
        draft = parse_event(strip_trigger(request.text), self.kernel.config.tz)
        if draft is None:
            return self.reply(HINT, intent)
        draft = replace(draft, title=nominative(draft.title))
        event = await self.add_event(draft, user_id=request.user_id, source=request.source,
                                     chat_id=request.meta.get("chat_id"))
        return self.reply(f"Добавила в календарь: {self.describe(event)}{self._remind_note(event)}",
                          intent, event_id=event.id)

    async def _cancel(self, request: Request, intent: str) -> Response:
        numbers = re.findall(r"\d+", request.text)
        if not numbers:
            return self.reply("Какое событие? Скажи «удали событие N» — номера в «календарь».", intent)
        event = await self.delete_event(int(numbers[0]), request.user_id)
        if event is None:
            return self.reply(f"События #{numbers[0]} нет.", intent)
        return self.reply(f"Удалила: {event.title}", intent)

    async def _import(self, request: Request) -> str:
        ref = strip_trigger(request.text).strip().strip("«»\"'")
        if not ref:
            return "Откуда? «импорт календаря C:\\путь\\calendar.ics» или ссылка на .ics."
        try:
            text = await asyncio.to_thread(read_source, ref)
        except (OSError, ValueError) as exc:
            return f"Не получилось прочитать календарь: {exc}"
        return await self.import_ics(text, user_id=request.user_id, source=request.source,
                                     chat_id=request.meta.get("chat_id"))

    def _listing(self, request: Request) -> str:
        zone = self.kernel.config.tz
        today = datetime.now(zone).replace(hour=0, minute=0, second=0, microsecond=0)
        lowered = request.text.lower()
        if "сегодня" in lowered:
            title, events = "Сегодня", self.store.between(request.user_id, today, today + timedelta(days=1))
        elif "завтра" in lowered:
            start = today + timedelta(days=1)
            title, events = "Завтра", self.store.between(request.user_id, start, start + timedelta(days=1))
        elif "недел" in lowered:
            title, events = "Ближайшие 7 дней", self.store.between(
                request.user_id, today, today + timedelta(days=7))
        else:
            title, events = "Ближайшие события", self.store.upcoming(request.user_id, LIST_LIMIT)
        if not events:
            return f"{title}: пусто."
        lines = [f"\U0001f4c5 {title}:"] + [f"  {self.describe(event)}" for event in events]
        lines.append("\nУдалить: «удали событие N»")
        return "\n".join(lines)

    # --- оформление и напоминания ----------------------------------------
    def describe(self, event: Event) -> str:
        zone = self.kernel.config.tz
        start, end = event.start.astimezone(zone), event.end.astimezone(zone)
        day = f"{WEEKDAYS[start.weekday()]} {start:%d.%m}"
        if event.all_day:
            last = (end - timedelta(seconds=1)).date()
            span = "весь день" if last == start.date() else f"по {last:%d.%m}"
        else:
            span = f"{start:%H:%M}–{end:%H:%M}" if end.date() == start.date() else \
                f"{start:%H:%M} – {end:%d.%m %H:%M}"
        where = f" · {event.location}" if event.location else ""
        return f"{day} {span} — {event.title}{where} (#{event.id})"

    def _remind_note(self, event: Event) -> str:
        if not event.job_id:
            return ""
        if event.all_day:
            return f"\nНапомню в {ALL_DAY_REMIND_HOUR}:00 в этот день."
        return f"\nНапомню за {self.kernel.config.calendar_remind_before} мин."

    def _reminder_time(self, event: Event) -> datetime | None:
        before = self.kernel.config.calendar_remind_before
        if not before:
            return None
        if event.all_day:
            local = event.start.astimezone(self.kernel.config.tz)
            moment = datetime.combine(local.date(), time(ALL_DAY_REMIND_HOUR), self.kernel.config.tz)
        else:
            moment = event.start - timedelta(minutes=before)
        return moment if moment > datetime.now(timezone.utc) else None

    async def _reschedule(self, event: Event) -> Event:
        """Время поменялось — старое напоминание снять, новое поставить."""
        if event.job_id:
            await self.kernel.scheduler.cancel(event.job_id)
        moment = self._reminder_time(event)
        job_id = None
        if moment is not None:
            local = event.start.astimezone(self.kernel.config.tz)
            payload = (f"Сегодня: {event.title}" if event.all_day else
                       f"В {local:%H:%M}: {event.title}")
            job_id = await self.kernel.scheduler.schedule(
                payload, moment, user_id=event.user_id, source=event.source,
                meta={"chat_id": event.chat_id, "calendar_event": event.id},
            )
        self.store.set_job(event.id, job_id)
        return self.store.get(event.id)

    # --- инструменты агента ------------------------------------------------
    def tools(self) -> list[Tool]:
        return [
            Tool(
                name="add_calendar_event",
                description="Добавить событие в календарь. Время по-русски: «завтра в 15 на 2 часа», «25.12 в 19:00»",
                args={"title": "что за событие", "when": "когда и надолго ли, по-русски"},
                run=self._tool_add,
                mutates=True,
                undo=self._tool_undo,
            ),
            Tool(
                name="list_calendar",
                description="Ближайшие события календаря",
                args={},
                run=self._tool_list,
            ),
        ]

    async def _tool_add(self, title: str = "", when: str = "", user_id: str = "local") -> ToolResult:
        draft = parse_event(when or title, self.kernel.config.tz)
        if draft is None:
            return ToolResult("не разобрала дату")
        if title.strip():
            draft = EventDraft(title.strip()[:200], draft.start, draft.end, all_day=draft.all_day)
        event = await self.add_event(draft, user_id=user_id)
        return ToolResult(f"добавлено: {self.describe(event)}", undo=str(event.id))

    async def _tool_undo(self, token: str) -> bool:
        try:
            return await self.delete_event(int(token)) is not None
        except (TypeError, ValueError):
            return False

    async def _tool_list(self, user_id: str = "local") -> str:
        events = self.store.upcoming(user_id, LIST_LIMIT)
        return "; ".join(self.describe(event) for event in events) or "событий нет"


def read_source(ref: str) -> str:
    """Текст .ics из файла или по ссылке (http, https, webcal). Не больше 2 МБ."""
    if re.match(r"^(https?|webcal)://", ref, re.I):
        url = re.sub(r"^webcal://", "https://", ref, flags=re.I)
        request = urllib.request.Request(url, headers={"User-Agent": "Amelia-Calendar/1.0"})
        with urllib.request.urlopen(request, timeout=FETCH_TIMEOUT) as response:
            raw = response.read(MAX_IMPORT_BYTES + 1)
    else:
        path = Path(ref).expanduser()
        if not path.is_file():
            raise ValueError(f"файла {path} нет")
        with path.open("rb") as handle:
            raw = handle.read(MAX_IMPORT_BYTES + 1)
    if len(raw) > MAX_IMPORT_BYTES:
        raise ValueError("файл больше 2 МБ")
    text = raw.decode("utf-8-sig", errors="replace")
    if "BEGIN:VCALENDAR" not in text.upper():
        raise ValueError("это не iCalendar (.ics)")
    return text
