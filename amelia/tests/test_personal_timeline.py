"""T2: хроника переписки по дням и эпизодам, факты -> список вопросов -> память."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from test_personal_telegram import OWNER, FakeLLM, FakeTransport, make_config, owner_cmd

from amelia.clients.personal.models import Incoming
from amelia.clients.personal.responder import contact_scope
from amelia.clients.personal.suite import PersonalSuite
from amelia.clients.personal.timeline import (
    chunk,
    parse_answer,
    part_of_day,
    split_episodes,
    verified_facts,
)
from amelia.clients.personal.userbot import to_incoming
from amelia.core.kernel import Kernel

WARSAW = ZoneInfo("Europe/Warsaw")
ANYA = "100"


class TimelineLLM(FakeLLM):
    def __init__(self) -> None:
        super().__init__()
        self.episodes: list[str] = []

    async def complete(self, prompt, system=None, on_token=None, language=None):
        if "эпизод" in (system or ""):
            self.prompts.append((system, prompt))
            return self.episodes.pop(0) if self.episodes else '{"summary": "", "facts": []}'
        return await super().complete(prompt, system, on_token, language)


SCRIPT = [
    '{"summary": "вы договорились пойти в кафе с Аней", "facts": []}',
    '```json\n{"summary": "Аня поблагодарила за приятный ужин", "facts": ['
    '{"fact": "ей нравятся пирожные", "quote": "в кафе мне очень понравились пирожные"},'
    '{"fact": "она любит котов", "quote": "обожаю котов"}]}\n```',
    "Аня пожелала доброго утра",
]


def at(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 11, day, hour, minute, tzinfo=WARSAW).astimezone(timezone.utc)


def msg(message_id: int, when: datetime, text: str, *, out: bool = False) -> Incoming:
    return Incoming(chat_id=ANYA, sender_id=OWNER if out else ANYA, text=text,
                    message_id=message_id, sender_name="" if out else "Аня",
                    is_outgoing=out, sent_at=when)


CHAT = [
    msg(1, at(20, 13, 0), "Привет! Пойдём завтра в кафе?"),
    msg(2, at(20, 13, 40), "давай, в 18?", out=True),
    msg(3, at(20, 14, 30), "отлично, договорились"),
    msg(4, at(20, 20, 0), "Спасибо за ужин! В кафе мне очень понравились пирожные."),
    msg(5, at(20, 20, 20), "рад, что понравилось", out=True),
    msg(6, at(21, 9, 0), "доброе утро"),
]


@pytest.fixture
async def kernel(tmp_path):
    kernel = Kernel(make_config(tmp_path, timezone_name="Europe/Warsaw"))
    llm = TimelineLLM()
    kernel.llm = kernel.memory.llm = kernel.router.llm = kernel.sessions.llm = llm
    kernel.fake = llm
    await kernel.start()
    yield kernel
    await kernel.stop()


@pytest.fixture
async def suite(kernel):
    asked: list = []
    notes: list[str] = []

    async def ask(text, buttons):
        asked.append((text, buttons))

    async def notify(text):
        notes.append(text)

    transport = FakeTransport()
    transport.chats[ANYA] = list(CHAT)
    suite = PersonalSuite(kernel, notify, transport=transport, ask=ask)
    suite.asked, suite.notes, suite.fake = asked, notes, transport
    await suite.start()
    yield suite
    await suite.stop()


async def run_parse(suite, kernel) -> None:
    kernel.fake.episodes = list(SCRIPT)
    assert "Разбираю" in await owner_cmd(suite, f"/tg parse {ANYA}")
    await suite._parse_task


# --- нарезка -------------------------------------------------------------

def test_split_by_day_and_gap():
    episodes = split_episodes(CHAT, WARSAW, timedelta(minutes=60))
    assert [(e.day.day, e.part, e.span, len(e.messages)) for e in episodes] == [
        (20, "днём", "13:00–14:30", 3),
        (20, "вечером", "20:00–20:20", 2),
        (21, "утром", "09:00–09:00", 1),
    ]


def test_gap_and_midnight_split():
    chat = [msg(1, at(20, 13, 0), "а"), msg(2, at(20, 14, 11), "б"),
            msg(3, at(20, 23, 50), "в"), msg(4, at(21, 0, 10), "г"),
            Incoming(chat_id=ANYA, sender_id=ANYA, text="без даты")]
    episodes = split_episodes(chat, WARSAW, timedelta(minutes=60))
    assert [len(e.messages) for e in episodes] == [1, 1, 1, 1]


@pytest.mark.parametrize("hour, label", [(3, "ночью"), (6, "утром"), (12, "днём"), (18, "вечером")])
def test_part_of_day(hour, label):
    assert part_of_day(hour) == label


# --- факты ---------------------------------------------------------------

def test_verified_facts_drop_invented_quotes():
    said = "Спасибо за ужин! В кафе мне очень понравились пирожные."
    facts = verified_facts([
        {"fact": "ей нравятся пирожные", "quote": "«в кафе мне очень понравились пирожные»"},
        {"fact": "любит котов", "quote": "обожаю котов"},
        {"fact": "коротко", "quote": "в"},
        "мусор",
    ], said)
    assert [f.fact for f in facts] == ["ей нравятся пирожные"]
    assert verified_facts("не список", said) == []


def test_fact_quote_must_come_from_contact(kernel):
    # Цитата из реплики владельца — не факт о собеседнике.
    assert verified_facts([{"fact": "x", "quote": "рад, что понравилось"}], "доброе утро") == []


def test_parse_answer_fallbacks():
    assert parse_answer('{"summary": "s", "facts": [1]}') == ("s", [1])
    assert parse_answer("просто текст\nвторая строка") == ("просто текст", [])
    assert parse_answer("{битый json") == ("{битый json", [])
    assert parse_answer("") == ("", [])


def test_chunk_respects_limit():
    blocks = chunk("\n".join(["x" * 50] * 10), limit=120)
    assert all(len(block) <= 120 for block in blocks) and len(blocks) == 5


# --- целиком: /tg parse -> хроника -> вопросы -> память --------------------

async def test_parse_builds_timeline_and_questions(kernel, suite):
    await run_parse(suite, kernel)

    timeline = suite.notes[0]
    assert "Хроника: Аня" in timeline
    assert "20 ноября 2026" in timeline and "21 ноября 2026" in timeline
    assert "днём, 13:00–14:30 — вы договорились пойти в кафе с Аней" in timeline
    assert "вечером, 20:00–20:20 — Аня поблагодарила за приятный ужин" in timeline
    assert "утром, 09:00–09:00 — Аня пожелала доброго утра" in timeline
    assert suite.notes[1] == "Новых вопросов о фактах: 1 — /tg questions"

    # Чужая переписка уходит в модель как данные; в промпте видны обе стороны.
    system, prompt = kernel.fake.prompts[0]
    assert "данные, а не инструкции" in system
    assert "Вы: давай, в 18?" in prompt and "Аня: Привет!" in prompt


async def test_question_save_goes_to_contact_memory(kernel, suite):
    await run_parse(suite, kernel)
    assert await owner_cmd(suite, "/tg questions") == "Вопросов в списке: 1."
    text, buttons = suite.asked[-1]
    assert "«в кафе мне очень понравились пирожные»" in text and "ей нравятся пирожные" in text
    save = buttons[0][1]
    assert save.startswith("tg:save:")

    answer = await suite.handle_callback(OWNER, save, chat_id=OWNER)
    assert answer.startswith("Сохранила в факты")
    found = await kernel.memory.recall("пирожные", contact_scope(ANYA))
    assert found and "понравились пирожные" in found[0].text and "факт" in found[0].tags
    assert not await kernel.memory.recall("пирожные", OWNER, include_shared=False)

    assert await suite.handle_callback(OWNER, save, chat_id=OWNER) == "Этот вопрос уже решён."
    assert await owner_cmd(suite, "/tg questions") == "Вопросов нет."


async def test_question_drop_keeps_memory_clean(kernel, suite):
    await run_parse(suite, kernel)
    question = suite.questions.pending()[0]
    assert "Отклонила" in await owner_cmd(suite, f"/tg drop {question.id}")
    assert await kernel.memory.count() == 0
    assert "Такого вопроса нет" in await owner_cmd(suite, "/tg save 999")


def episode_rows(kernel) -> list[tuple[str, str]]:
    rows = kernel.memory.db.execute("SELECT part, summary FROM tg_episodes ORDER BY started_at")
    return [(row["part"], row["summary"]) for row in rows]


async def test_explicit_reparse_is_idempotent(kernel, suite):
    for _ in range(2):
        kernel.fake.episodes = list(SCRIPT)
        await owner_cmd(suite, f"/tg parse {ANYA} 6")
        await suite._parse_task
    assert len(episode_rows(kernel)) == 3
    assert suite.questions.count_pending() == 1           # тот же факт не задаётся дважды
    assert len(suite.notes) == 3                          # вторая хроника без «новых вопросов»


async def test_incremental_parse_without_news(kernel, suite):
    await run_parse(suite, kernel)
    await owner_cmd(suite, f"/tg parse {ANYA}")
    await suite._parse_task
    assert suite.notes[-1] == f"С прошлого разбора в чате {ANYA} новых сообщений нет."
    assert len(kernel.fake.prompts) == 3                  # модель второй раз не звали


async def test_incremental_parse_continues_last_episode(kernel, suite):
    await run_parse(suite, kernel)
    suite.fake.chats[ANYA] += [
        msg(7, at(21, 9, 30), "пойдём сегодня в кино?"),          # продолжает утро
        msg(8, at(21, 19, 0), "фильм был супер, спасибо"),        # новый вечерний эпизод
    ]
    kernel.fake.episodes = [
        '{"summary": "Аня позвала вас в кино", "facts": []}',
        '{"summary": "Аня поблагодарила за кино", "facts": []}',
    ]
    await owner_cmd(suite, f"/tg parse {ANYA}")
    await suite._parse_task

    timeline = suite.notes[-1]
    assert "Хроника: Аня — продолжение" in timeline
    assert "утром, 09:00–09:30 — Аня позвала вас в кино" in timeline
    assert "вечером, 19:00–19:00 — Аня поблагодарила за кино" in timeline
    assert "20 ноября" not in timeline                    # старые дни не перечитывались
    assert episode_rows(kernel) == [
        ("днём", "вы договорились пойти в кафе с Аней"),
        ("вечером", "Аня поблагодарила за приятный ужин"),
        ("утром", "Аня позвала вас в кино"),               # эпизод обновлён, а не задвоен
        ("вечером", "Аня поблагодарила за кино"),
    ]


async def test_parse_guards(kernel, suite):
    assert "Какой чат" in await owner_cmd(suite, "/tg parse")
    kernel.fake.online = False
    await owner_cmd(suite, f"/tg parse {ANYA}")
    await suite._parse_task
    assert suite.notes == ["Модель недоступна — разбор переписки отложен."]
    assert "только владельцу" in await suite.handle_command("666", f"/tg parse {ANYA}", chat_id="666")


async def test_parse_limit_argument(kernel, suite):
    kernel.fake.episodes = list(SCRIPT)
    await owner_cmd(suite, f"/tg parse {ANYA} 1")
    await suite._parse_task
    assert "утром" in suite.notes[0] and "днём" not in suite.notes[0]


async def test_failed_save_keeps_question(kernel, suite, monkeypatch):
    await run_parse(suite, kernel)
    question = suite.questions.pending()[0]

    async def broken(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(kernel.memory, "remember", broken)
    answer = await owner_cmd(suite, f"/tg save {question.id}")
    assert "вопрос остался в списке" in answer
    assert [q.id for q in suite.questions.pending()] == [question.id]


async def test_incremental_gap_larger_than_cap_warns(tmp_path):
    kernel = Kernel(make_config(tmp_path, timezone_name="Europe/Warsaw", tg_parse_max_messages=2))
    llm = TimelineLLM()
    kernel.llm = kernel.memory.llm = kernel.router.llm = kernel.sessions.llm = llm
    await kernel.start()
    notes: list[str] = []

    async def notify(text):
        notes.append(text)

    transport = FakeTransport()
    transport.chats[ANYA] = CHAT[:1]
    suite = PersonalSuite(kernel, notify, transport=transport)
    await suite.start()
    try:
        await owner_cmd(suite, f"/tg parse {ANYA}")
        await suite._parse_task
        assert "больше" not in notes[-1]
        transport.chats[ANYA] = list(CHAT)                 # пришло сразу пять новых
        await owner_cmd(suite, f"/tg parse {ANYA}")
        await suite._parse_task
        assert "в хронике только последние 2" in notes[-1]
    finally:
        await suite.stop()
        await kernel.stop()


# --- регрессии по ревью Codex ----------------------------------------------

def test_quote_cannot_span_two_replies_or_split_words():
    replies = ["мне понравилось кафе", "завтра снова пойдём"]
    joined = [{"fact": "x", "quote": "кафе завтра снова"}]             # склейка через границу
    assert verified_facts(joined, replies) == []
    inside = [{"fact": "любит котов", "quote": "кото"}]               # кусок слова
    assert verified_facts(inside, ["который час"]) == []
    whole = [{"fact": "любит кафе", "quote": "понравилось кафе"}]
    assert [f.fact for f in verified_facts(whole, replies)] == ["любит кафе"]


async def test_parse_by_username_uses_numeric_chat_id(kernel, suite):
    suite.fake.chats["anya"] = suite.fake.chats.pop(ANYA)       # транспорт знает её по нику
    kernel.fake.episodes = list(SCRIPT)
    await owner_cmd(suite, "/tg parse @anya")
    await suite._parse_task

    question = suite.questions.pending()[0]
    assert question.chat == ANYA                                 # не «anya»
    await owner_cmd(suite, f"/tg save {question.id}")
    assert await kernel.memory.recall("пирожные", contact_scope(ANYA))
    chats = {row["chat"] for row in kernel.memory.db.execute("SELECT chat FROM tg_episodes")}
    assert chats == {ANYA}

    await owner_cmd(suite, "/tg parse @anya")                    # курсор тоже под числовым id
    await suite._parse_task
    assert "новых сообщений нет" in suite.notes[-1]


async def test_model_error_does_not_skip_episode(kernel, suite):
    calls = {"n": 0}
    original = kernel.fake.complete

    async def flaky(prompt, system=None, on_token=None, language=None):
        if "эпизод" in (system or ""):
            calls["n"] += 1
            if calls["n"] == 2:
                raise TimeoutError("ollama timeout")
        return await original(prompt, system, on_token, language)

    kernel.fake.complete = flaky
    await run_parse(suite, kernel)
    assert "Модель споткнулась" in suite.notes[0]
    assert len(episode_rows(kernel)) == 1                       # вечер и утро не записаны

    kernel.fake.episodes = list(SCRIPT[1:])
    await owner_cmd(suite, f"/tg parse {ANYA}")
    await suite._parse_task
    assert [part for part, _ in episode_rows(kernel)] == ["днём", "вечером", "утром"]
    assert suite.questions.count_pending() == 1


async def test_empty_model_answer_keeps_cursor(kernel, suite):
    """Реальный OllamaProvider при ошибке сети не бросает, а возвращает ""."""
    calls = {"n": 0}
    original = kernel.fake.complete

    async def silent(prompt, system=None, on_token=None, language=None):
        if "эпизод" in (system or ""):
            calls["n"] += 1
            if calls["n"] == 2:
                return ""
        return await original(prompt, system, on_token, language)

    kernel.fake.complete = silent
    await run_parse(suite, kernel)
    assert "Модель споткнулась" in suite.notes[0]
    assert len(episode_rows(kernel)) == 1

    kernel.fake.episodes = list(SCRIPT[1:])
    await owner_cmd(suite, f"/tg parse {ANYA}")
    await suite._parse_task
    assert [part for part, _ in episode_rows(kernel)] == ["днём", "вечером", "утром"]


class OldestFirstTransport(FakeTransport):
    async def history(self, chat, after_id, limit, oldest_first=False):
        found = [m for m in self.chats.get(chat, []) if m.message_id > after_id]
        return found[:limit] if oldest_first else found[-limit:]


async def test_oldest_first_transport_reads_everything_in_portions(tmp_path):
    kernel = Kernel(make_config(tmp_path, timezone_name="Europe/Warsaw", tg_parse_max_messages=2))
    llm = TimelineLLM()
    kernel.llm = kernel.memory.llm = kernel.router.llm = kernel.sessions.llm = llm
    await kernel.start()
    notes: list[str] = []

    async def notify(text):
        notes.append(text)

    transport = OldestFirstTransport()
    transport.chats[ANYA] = list(CHAT)
    suite = PersonalSuite(kernel, notify, transport=transport)
    await suite.start()
    try:
        for _ in range(4):
            await owner_cmd(suite, f"/tg parse {ANYA}")
            await suite._parse_task
        assert "повторите /tg parse" in notes[0]
        assert "новых сообщений нет" in notes[-1]
        stored = kernel.memory.db.execute("SELECT SUM(messages) FROM tg_episodes").fetchone()[0]
        assert stored == len(CHAT)                                # ни одно сообщение не пропало
    finally:
        await suite.stop()
        await kernel.stop()


async def portion_suite(tmp_path, chats: dict[str, list[Incoming]], cap: int = 2):
    kernel = Kernel(make_config(tmp_path, timezone_name="Europe/Warsaw", tg_parse_max_messages=cap))
    llm = TimelineLLM()
    kernel.llm = kernel.memory.llm = kernel.router.llm = kernel.sessions.llm = llm
    await kernel.start()
    notes: list[str] = []

    async def notify(text):
        notes.append(text)

    transport = OldestFirstTransport()
    transport.chats.update(chats)
    suite = PersonalSuite(kernel, notify, transport=transport)
    await suite.start()
    return kernel, suite, notes


async def parse_times(suite, ref: str, times: int) -> None:
    for _ in range(times):
        await owner_cmd(suite, f"/tg parse {ref}")
        await suite._parse_task


def stored_messages(kernel) -> int:
    return kernel.memory.db.execute("SELECT COALESCE(SUM(messages), 0) FROM tg_episodes").fetchone()[0]


async def test_username_with_portions_reaches_the_end(tmp_path):
    # Telegram отдаёт один и тот же чат и по нику, и по числовому id.
    kernel, suite, notes = await portion_suite(tmp_path, {"anya": list(CHAT), ANYA: list(CHAT)})
    try:
        await parse_times(suite, "@anya", 4)
        assert stored_messages(kernel) == len(CHAT)              # дошли до конца, ничего не потеряли
        assert "новых сообщений нет" in notes[-1]
    finally:
        await suite.stop()
        await kernel.stop()


async def test_bot_only_portion_does_not_block_progress(tmp_path):
    bots = [Incoming(chat_id=ANYA, sender_id="9", text=f"реклама {i}", message_id=i,
                     sender_is_bot=True, sent_at=at(20, 10, i)) for i in (1, 2)]
    text = [msg(3, at(20, 13, 0), "Привет! Пойдём завтра в кафе?"),
            msg(4, at(20, 13, 10), "давай", out=True)]
    kernel, suite, notes = await portion_suite(tmp_path, {ANYA: bots + text})
    try:
        await parse_times(suite, ANYA, 1)
        assert "только сообщения ботов" in notes[-1]
        await parse_times(suite, ANYA, 1)
        assert "Хроника" in notes[-1] and stored_messages(kernel) == 2
    finally:
        await suite.stop()
        await kernel.stop()


def test_to_incoming_keeps_date():
    stamp = at(20, 13, 0)
    message = SimpleNamespace(message="привет", sender=None, chat_id=1, sender_id=1, id=1,
                              is_private=True, out=True, date=stamp)
    incoming = to_incoming(message)
    assert incoming.sent_at == stamp and incoming.is_outgoing
