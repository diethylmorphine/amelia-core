"""T13: календарь — разбор дат, .ics туда и обратно, напоминания, команды через ядро."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from amelia.config import Config
from amelia.core.context import Request
from amelia.core.kernel import Kernel
from amelia.core.logic.intents import Intent
from amelia.core.logic.rules import match_rules
from amelia.modules.calendar import ics
from amelia.modules.calendar.dates import EventDraft, parse_event

WARSAW = ZoneInfo("Europe/Warsaw")
NOW = datetime(2026, 11, 29, 10, 0, tzinfo=WARSAW)      # воскресенье


class OfflineLLM:
    async def available(self, recheck: bool = False) -> bool:
        return False

    async def complete(self, prompt, system=None, on_token=None, language=None) -> str:
        return ""

    async def embed(self, text: str) -> list[float]:
        return []


async def start_kernel(tmp_path, **overrides) -> Kernel:
    config = Config(db_path=tmp_path / "t.db", vault_path=tmp_path / "v", health_port=0,
                    calendar_path=tmp_path / "out" / "calendar.ics", timezone_name="Europe/Warsaw",
                    scheduler_tick=0.1, **overrides)
    kernel = Kernel(config)
    kernel.llm = kernel.memory.llm = kernel.router.llm = kernel.sessions.llm = OfflineLLM()
    await kernel.start()
    return kernel


@pytest.fixture
async def kernel(tmp_path):
    kernel = await start_kernel(tmp_path)
    yield kernel
    await kernel.stop()


async def ask(kernel, text: str) -> str:
    return (await kernel.ask(Request(text=text))).text


def local(moment: datetime) -> datetime:
    return moment.astimezone(WARSAW)


async def reminder_jobs(kernel):
    return await kernel.scheduler.pending("local")


# --- разбор дат -----------------------------------------------------------

def test_tomorrow_with_time_and_duration():
    draft = parse_event("встречу с Аней завтра в 15 на 2 часа", WARSAW, now=NOW)
    assert draft.title == "Встречу с Аней"
    assert local(draft.start) == datetime(2026, 11, 30, 15, 0, tzinfo=WARSAW)
    assert local(draft.end) == datetime(2026, 11, 30, 17, 0, tzinfo=WARSAW)
    assert not draft.all_day


def test_explicit_dates_and_until():
    numeric = parse_event("ужин 25.12 в 19:00 до 22:30", WARSAW, now=NOW)
    assert (local(numeric.start).date().isoformat(), f"{local(numeric.end):%H:%M}") == ("2026-12-25", "22:30")
    worded = parse_event("отпуск 5 января весь день", WARSAW, now=NOW)
    assert worded.all_day and local(worded.start).date().isoformat() == "2027-01-05"   # прошло → след. год
    assert worded.end - worded.start == timedelta(days=1)
    assert worded.title == "Отпуск"


def test_day_without_time_is_all_day_and_default_hour_long():
    assert parse_event("завтра день рождения мамы", WARSAW, now=NOW).all_day
    timed = parse_event("созвон в пятницу в 10", WARSAW, now=NOW)
    assert timed.end - timed.start == timedelta(hours=1) and local(timed.start).weekday() == 4


def test_title_goes_to_nominative_after_command():
    from amelia.modules.calendar.dates import nominative
    assert nominative("Встречу с Аней") == "Встреча с Аней"
    assert nominative("Лекцию по физике") == "Лекция по физике"
    assert nominative("Ужин") == "Ужин" and nominative("Кафе") == "Кафе"


@pytest.mark.parametrize(("text", "title", "when"), [
    ("на завтра бильярд на 7 вечера", "Бильярд", "30.11 19:00"),
    ("завтра бильярд в 7 вечера", "Бильярд", "30.11 19:00"),
    ("бильярд завтра около 7 вечера", "Бильярд", "30.11 19:00"),
    ("завтра в 7 утра пробежка", "Пробежка", "30.11 07:00"),
    ("завтра в 2 часа дня обед", "Обед", "30.11 14:00"),
    ("завтра в 12 ночи звонок", "Звонок", "30.11 00:00"),
    ("кино завтра около 8", "Кино", "30.11 08:00"),
    ("5 декабря в 6 вечера ужин", "Ужин", "05.12 18:00"),
])
def test_spoken_time_with_part_of_day(text, title, when):
    draft = parse_event(text, WARSAW, now=NOW)
    assert not draft.all_day
    assert (draft.title, f"{local(draft.start):%d.%m %H:%M}") == (title, when)


def test_duration_is_not_mistaken_for_time():
    draft = parse_event("встреча завтра в 15 на 2 часа", WARSAW, now=NOW)
    assert f"{local(draft.start):%H:%M}" == "15:00" and draft.end - draft.start == timedelta(hours=2)


async def test_schedule_command_with_evening_time(kernel):
    answer = await ask(kernel, "запланируй на завтра бильярд на 7 вечера")
    assert "19:00" in answer and "весь день" not in answer


def test_garbage_is_not_an_event():
    assert parse_event("просто какой-то текст", WARSAW, now=NOW) is None
    assert parse_event("31.02 в 10", WARSAW, now=NOW) is None


def test_rules_route_calendar_before_notes_and_reminders():
    assert match_rules("запиши в календарь встречу завтра в 15") == Intent.CAL_ADD
    assert match_rules("запиши купить хлеб") == Intent.NOTE
    assert match_rules("что у меня завтра") == Intent.CAL_LIST
    assert match_rules("удали событие 3") == Intent.CAL_CANCEL
    assert match_rules("напомни завтра в 9 позвонить") == Intent.REMIND


# --- iCalendar --------------------------------------------------------------

GOOGLE_LIKE = (
    "BEGIN:VCALENDAR\r\nPRODID:-//Google Inc//Google Calendar 70.9054//EN\r\nVERSION:2.0\r\n"
    "BEGIN:VEVENT\r\nDTSTART;TZID=Europe/Moscow:20261203T190000\r\nDTEND;TZID=Europe/Moscow:"
    "20261203T203000\r\nUID:abc@google.com\r\nSUMMARY:Ужин\\, кафе «Пушкин»\r\nLOCATION:Тверская"
    "\\, 26\r\nBEGIN:VALARM\r\nACTION:DISPLAY\r\nSUMMARY:не это\r\nTRIGGER:-PT10M\r\nEND:VALARM\r\n"
    "END:VEVENT\r\n"
    "BEGIN:VEVENT\r\nDTSTART;VALUE=DATE:20261231\r\nDTEND;VALUE=DATE:20270102\r\nUID:ny@google.com\r\n"
    "SUMMARY:Новый год у родите\r\n лей\r\nRRULE:FREQ=YEARLY\r\nEND:VEVENT\r\n"
    "BEGIN:VEVENT\r\nDTSTART:20261205T080000Z\r\nDURATION:PT45M\r\nUID:cancel@x\r\nSTATUS:CANCELLED\r\n"
    "SUMMARY:Отменено\r\nEND:VEVENT\r\n"
    "BEGIN:VEVENT\r\nDTSTART:20261206T080000Z\r\nDURATION:PT45M\r\nUID:gym@x\r\nSUMMARY:Зал\r\nEND:VEVENT\r\n"
    "END:VCALENDAR\r\n"
)


def test_load_understands_real_world_ics():
    dinner, new_year, gym = ics.load(GOOGLE_LIKE, WARSAW)
    assert dinner.title == "Ужин, кафе «Пушкин»" and dinner.location == "Тверская, 26"
    assert dinner.start == datetime(2026, 12, 3, 16, 0, tzinfo=timezone.utc)   # Москва +3
    assert new_year.all_day and new_year.recurring and new_year.title == "Новый год у родителей"
    assert new_year.end - new_year.start == timedelta(days=2)
    assert gym.end - gym.start == timedelta(minutes=45) and gym.uid == "gym@x"


def test_dump_roundtrip_and_line_folding():
    class Saved:
        def __init__(self, draft, uid):
            self.__dict__.update(draft.__dict__, uid=uid)

    long_title = "Очень длинное название встречи, чтобы строка точно перенеслась; с запятыми"
    drafts = [parse_event(f"{long_title} завтра в 15", WARSAW, now=NOW),
              parse_event("отпуск 5 января весь день", WARSAW, now=NOW)]
    text = ics.dump([Saved(d, f"id{i}@amelia") for i, d in enumerate(drafts)], WARSAW)
    assert all(len(line.encode()) <= 75 for line in text.split("\r\n"))
    assert "DTSTART;VALUE=DATE:20270105" in text
    back = ics.load(text, WARSAW)
    assert [(b.title, b.start, b.end, b.all_day) for b in back] == [
        (d.title, d.start, d.end, d.all_day) for d in drafts]


SERIES = (
    "BEGIN:VCALENDAR\r\nVERSION:2.0\r\n"
    "BEGIN:VEVENT\r\nUID:team@x\r\nSUMMARY:Планёрка\r\nDTSTART;TZID=Europe/Warsaw:20260901T100000\r\n"
    "DTEND;TZID=Europe/Warsaw:20260901T103000\r\nRRULE:FREQ=WEEKLY;BYDAY=TU,TH\r\n"
    "{exdate}END:VEVENT\r\n"
    "{moved}END:VCALENDAR\r\n"
)
MOVED = ("BEGIN:VEVENT\r\nUID:team@x\r\nRECURRENCE-ID;TZID=Europe/Warsaw:20261203T100000\r\n"
         "SUMMARY:Планёрка (перенос)\r\nDTSTART;TZID=Europe/Warsaw:20261203T150000\r\n"
         "DTEND;TZID=Europe/Warsaw:20261203T153000\r\nEND:VEVENT\r\n")


def test_weekly_series_takes_next_occurrence_by_wall_clock():
    (event,) = ics.load(SERIES.format(exdate="", moved=""), WARSAW, now=NOW)
    # сентябрь был летним временем, декабрь — зимнее: планёрка всё равно в 10:00
    assert local(event.start) == datetime(2026, 12, 1, 10, 0, tzinfo=WARSAW)
    assert event.end - event.start == timedelta(minutes=30) and event.recurring


def test_exdate_and_moved_occurrence_are_skipped_in_series():
    exdate = "EXDATE;TZID=Europe/Warsaw:20261201T100000\r\n"
    series, moved = ics.load(SERIES.format(exdate=exdate, moved=MOVED), WARSAW, now=NOW)
    assert local(series.start) == datetime(2026, 12, 8, 10, 0, tzinfo=WARSAW)   # вт снят, чт перенесён
    assert series.uid == "team@x"
    assert moved.uid == "team@x#20261203T090000Z" and not moved.recurring
    assert local(moved.start) == datetime(2026, 12, 3, 15, 0, tzinfo=WARSAW)


def test_recurrence_edges():
    from amelia.modules.calendar.recur import Unsupported, next_occurrence

    def nxt(start, rule, after=NOW):
        return next_occurrence(start, rule, WARSAW, after, timedelta(hours=1))

    jan31 = datetime(2026, 1, 31, 9, 0, tzinfo=WARSAW)
    assert local(nxt(jan31, "FREQ=MONTHLY")).date().isoformat() == "2026-12-31"      # 30-дневные пропущены
    leap = datetime(2024, 2, 29, 12, 0, tzinfo=WARSAW)
    assert local(nxt(leap, "FREQ=YEARLY")).date().isoformat() == "2028-02-29"
    old = datetime(2000, 1, 1, 8, 0, tzinfo=WARSAW)
    assert local(nxt(old, "FREQ=DAILY")) == datetime(2026, 11, 30, 8, 0, tzinfo=WARSAW)   # без перебора 26 лет
    assert nxt(old, "FREQ=DAILY;COUNT=3") is None
    assert nxt(old, "FREQ=WEEKLY;UNTIL=20261101T000000Z") is None
    workdays = nxt(datetime(2026, 11, 2, 9, 0, tzinfo=WARSAW), "FREQ=DAILY;BYDAY=MO,TU,WE,TH,FR")
    assert local(workdays).weekday() == 0                   # воскресенье → понедельник
    with pytest.raises(Unsupported):
        nxt(jan31, "FREQ=MONTHLY;BYDAY=2TU")
    with pytest.raises(Unsupported):
        nxt(jan31, "FREQ=YEARLY;BYMONTH=2;BYMONTHDAY=30")


def test_unsupported_series_keeps_first_occurrence():
    text = SERIES.format(exdate="", moved="").replace("BYDAY=TU,TH", "BYSETPOS=-1;BYDAY=TU")
    (event,) = ics.load(text, WARSAW, now=NOW)
    assert local(event.start) == datetime(2026, 9, 1, 10, 0, tzinfo=WARSAW)


# --- модуль через ядро -------------------------------------------------------

async def test_add_list_delete_with_reminder(kernel):
    answer = await ask(kernel, "добавь в календарь встречу с Аней завтра в 15 на 2 часа")
    assert "Встреча с Аней" in answer and "15:00–17:00" in answer and "Напомню за 30 мин" in answer

    jobs = await reminder_jobs(kernel)
    assert len(jobs) == 1 and jobs[0].payload == "В 15:00: Встреча с Аней"
    assert local(jobs[0].when).strftime("%H:%M") == "14:30"

    assert "Встреча с Аней" in await ask(kernel, "что у меня завтра")
    assert "пусто" in await ask(kernel, "что у меня сегодня")

    event_id = jobs[0].meta["calendar_event"]
    assert "Удалила" in await ask(kernel, f"удали событие {event_id}")
    assert await reminder_jobs(kernel) == []
    assert "Ближайшие события: пусто" in await ask(kernel, "календарь")


async def test_export_writes_ics_for_other_calendars(kernel):
    await ask(kernel, "запланируй ужин 25.12 в 19:00")
    answer = await ask(kernel, "экспорт календаря")
    path = kernel.config.calendar_path
    assert str(path) in answer and path.exists()
    assert "SUMMARY:Ужин" in path.read_text(encoding="utf-8")


async def test_import_is_idempotent_and_reschedules_on_change(kernel, tmp_path):
    soon = datetime.now(timezone.utc) + timedelta(days=2)
    template = ("BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\nUID:team@corp\r\nDTSTART:{start}\r\n"
                "DTEND:{end}\r\nSUMMARY:Планёрка\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n")

    def write(start: datetime) -> str:
        file = tmp_path / "work.ics"
        file.write_text(template.format(start=start.strftime("%Y%m%dT%H%M%SZ"),
                                        end=(start + timedelta(hours=1)).strftime("%Y%m%dT%H%M%SZ")),
                        encoding="utf-8")
        return str(file)

    path = write(soon)
    assert "новых 1" in await ask(kernel, f"импорт календаря {path}")
    assert "без изменений 1" in await ask(kernel, f"импорт календаря {path}")
    first = await reminder_jobs(kernel)

    write(soon + timedelta(hours=3))                      # встречу перенесли
    assert "обновлено 1" in await ask(kernel, f"импорт календаря {path}")
    second = await reminder_jobs(kernel)
    assert len(second) == 1 and second[0].id != first[0].id
    assert second[0].when - first[0].when == timedelta(hours=3)
    assert "не iCalendar" in await ask(kernel, f"импорт календаря {tmp_path / 't.db'}")
    assert "нет" in await ask(kernel, "импорт календаря C:/нет/такого.ics")


async def test_no_reminder_when_disabled_or_too_late(tmp_path):
    kernel = await start_kernel(tmp_path, calendar_remind_before=0)
    try:
        assert "Напомню" not in await ask(kernel, "добавь в календарь созвон завтра в 15")
        assert await reminder_jobs(kernel) == []
    finally:
        await kernel.stop()

    kernel = await start_kernel(tmp_path / "b", calendar_remind_before=120)
    try:
        await ask(kernel, "добавь в календарь звонок через 30 минут")
        assert await reminder_jobs(kernel) == []         # за 2 часа до — уже в прошлом
    finally:
        await kernel.stop()


async def test_agent_tool_add_and_undo(kernel):
    module = kernel.modules.by_name("calendar")
    tools = {tool.name: tool for tool in module.tools()}
    result = await tools["add_calendar_event"].run(title="Стоматолог", when="послезавтра в 11")
    assert "Стоматолог" in result.text
    assert "Стоматолог" in await tools["list_calendar"].run()
    assert await tools["add_calendar_event"].undo(result.undo) is True
    assert await tools["list_calendar"].run() == "событий нет"


async def test_same_uid_from_another_user_does_not_touch_owner_event(kernel):
    """Ревью Codex T13: upsert по UID не должен пересекать границу пользователя."""
    module = kernel.modules.by_name("calendar")
    draft = parse_event("кафе с Олегом завтра в 19", kernel.config.tz)
    shared = EventDraft(draft.title, draft.start, draft.end, uid="same@corp")
    mine = await module.add_event(shared, user_id="owner", source="telegram", chat_id=1)
    other = await module.add_event(EventDraft("Чужое", draft.start, draft.end, uid="same@corp"),
                                   user_id="guest", source="cli")
    assert other.id != mine.id and other.uid == "guest:same@corp"
    kept = module.store.get(mine.id)
    assert (kept.title, kept.user_id, kept.job_id) == (mine.title, "owner", mine.job_id)
    assert module.store.by_uid("same@corp", "guest").id == other.id
    again = await module.add_event(EventDraft("Чужое", draft.start, draft.end, uid="same@corp"),
                                   user_id="guest", source="cli")
    assert again.id == other.id                                   # повтор — тот же гостевой


async def test_new_recipient_moves_reminder(kernel):
    """Ревью Codex T13: те же время и название, другой чат — напоминание к новому получателю."""
    module = kernel.modules.by_name("calendar")
    draft = parse_event("созвон завтра в 15", kernel.config.tz)
    first = await module.add_event(EventDraft(draft.title, draft.start, draft.end, uid="call@x"),
                                   source="telegram", chat_id=1)
    moved = await module.add_event(EventDraft(draft.title, draft.start, draft.end, uid="call@x"),
                                   source="telegram", chat_id=2)
    assert moved.id == first.id and moved.job_id != first.job_id
    (job,) = await reminder_jobs(kernel)
    assert job.meta["chat_id"] == "2"


async def test_public_contract_for_telegram_and_sync(kernel):
    """T14/T15 зовут add_event напрямую: чужой текст — только данные для parse_event."""
    module = kernel.modules.by_name("calendar")
    draft = parse_event("кафе с Олегом завтра в 19", kernel.config.tz)
    event = await module.add_event(draft, user_id="local", source="telegram", chat_id=42)
    assert event.source == "telegram" and event.chat_id == "42" and event.job_id
    job = (await reminder_jobs(kernel))[0]
    assert job.source == "telegram" and job.meta["chat_id"] == "42"
    same = await module.add_event(EventDraft(draft.title, draft.start, draft.end, uid=event.uid),
                                  user_id="local", source="telegram", chat_id=42)
    assert same.id == event.id and same.job_id == event.job_id   # без изменений — без перепланирования
