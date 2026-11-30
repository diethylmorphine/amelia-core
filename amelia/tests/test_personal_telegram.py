"""Личный Telegram: политика, автоответчик, дайджест, команды владельца.

Telegram и Ollama подменены: транспорт пишет в списки, модель отвечает по сценарию.
"""

from __future__ import annotations

import asyncio
import sys
from types import SimpleNamespace

import pytest

from amelia.clients.personal.digest import DIGEST_KIND, filter_noise, is_noise
from amelia.clients.personal.models import ESCALATE, IGNORE, REPLY, Incoming
from amelia.clients.personal.policy import ReplyPolicy, is_owner
from amelia.clients.personal.responder import Debouncer, contact_scope
from amelia.clients.personal.suite import PersonalSuite
from amelia.clients.personal.userbot import peer, to_incoming
from amelia.config import Config
from amelia.core.kernel import Kernel

OWNER = "42"
FRIEND = "100"


class FakeLLM:
    def __init__(self) -> None:
        self.online = True
        self.reply = "Привет! Владелец сейчас занят, ответит позже."
        self.digest = "- решили встречаться в пятницу"
        self.prompts: list[tuple[str, str]] = []

    async def available(self, recheck: bool = False) -> bool:
        return self.online

    async def embed(self, text: str) -> list[float]:
        return []

    async def complete(self, prompt: str, system: str | None = None, on_token=None,
                       language: str | None = None) -> str:
        self.prompts.append((system or "", prompt))
        if "дайджест" in (system or ""):
            return self.digest
        return self.reply


class FakeTransport:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []
        self.typed: list[tuple[str, float]] = []
        self.chats: dict[str, list[Incoming]] = {}
        self.started = False

    async def start(self, on_message) -> None:
        self.started = True
        self.on_message = on_message

    async def stop(self) -> None:
        self.started = False

    async def send(self, chat_id: str, text: str) -> None:
        self.sent.append((chat_id, text))

    async def typing(self, chat_id: str, seconds: float) -> None:
        self.typed.append((chat_id, seconds))

    async def history(self, chat: str, after_id: int, limit: int) -> list[Incoming]:
        return [m for m in self.chats.get(chat, []) if m.message_id > after_id][-limit:]


def make_config(tmp_path, **overrides) -> Config:
    base = dict(
        db_path=tmp_path / "t.db", vault_path=tmp_path / "vault", health_port=0,
        owner_id=OWNER, tg_whitelist=(FRIEND,), tg_autoreply_enabled=True,
        tg_debounce=0.01, tg_reply_min_interval=0.0, tg_typing_cps=1000.0,
        tg_digest_enabled=True, tg_digest_chats=("news",), upkeep_enabled=False,
    )
    base.update(overrides)
    return Config(**base)


def dm(text: str, sender: str = FRIEND, **extra) -> Incoming:
    return Incoming(chat_id=sender, sender_id=sender, text=text, **extra)


@pytest.fixture
async def kernel(tmp_path):
    kernel = Kernel(make_config(tmp_path))
    llm = FakeLLM()
    kernel.llm = kernel.memory.llm = kernel.router.llm = kernel.sessions.llm = llm
    kernel.fake = llm
    await kernel.start()
    yield kernel
    await kernel.stop()


@pytest.fixture
async def suite(kernel):
    notes: list[str] = []

    async def notify(text: str) -> None:
        notes.append(text)

    transport = FakeTransport()
    suite = PersonalSuite(kernel, notify, transport=transport)
    suite.notes, suite.fake = notes, transport
    await suite.start()
    yield suite
    await suite.stop()


async def settle(seconds: float = 0.08) -> None:
    await asyncio.sleep(seconds)


async def owner_cmd(suite, text: str, **extra):
    """Команда владельца из его личного чата с ботом (chat_id == owner_id)."""
    return await suite.handle_command(OWNER, text, chat_id=OWNER, **extra)


# --- политика ------------------------------------------------------------

class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.mark.parametrize("message, reason", [
    (dm("привет", is_outgoing=True), "self"),
    (dm("привет", sender=OWNER), "self"),
    (dm("привет", sender_is_bot=True), "bot"),
    (dm("   "), "empty"),
    (dm("привет", sender="777"), "not_whitelisted"),
    (Incoming(chat_id="-1001", sender_id=FRIEND, text="всем привет", is_private=False), "group"),
])
def test_policy_never_replies(tmp_path, message, reason):
    decision = ReplyPolicy(make_config(tmp_path)).decide(message)
    assert decision.action == IGNORE
    assert decision.reason == reason


def test_blacklist_beats_whitelist(tmp_path):
    config = make_config(tmp_path, tg_whitelist=(FRIEND, "spammer"), tg_blacklist=("spammer",))
    decision = ReplyPolicy(config).decide(dm("купи", sender="5", sender_username="Spammer"))
    assert decision.reason == "blacklist"


def test_username_whitelist_and_open_mode(tmp_path):
    by_name = ReplyPolicy(make_config(tmp_path, tg_whitelist=("alice",)))
    assert by_name.decide(dm("hi", sender="9", sender_username="@Alice")).action == REPLY
    open_mode = ReplyPolicy(make_config(tmp_path, tg_whitelist=(), tg_whitelist_only=False))
    assert open_mode.decide(dm("hi", sender="9")).action == REPLY


def test_escalation_keyword(tmp_path):
    decision = ReplyPolicy(make_config(tmp_path)).decide(dm("Это СРОЧНО, перезвони"))
    assert decision.action == ESCALATE


def test_rate_limits(tmp_path):
    clock = Clock()
    config = make_config(tmp_path, tg_reply_min_interval=30.0, tg_max_replies_per_hour=2,
                         tg_whitelist=(FRIEND, "200", "300"))
    policy = ReplyPolicy(config, clock=clock)

    policy.record_reply(FRIEND)
    assert policy.decide(dm("ещё")).reason == "rate_limited"     # пауза в чате
    clock.now += 31
    assert policy.decide(dm("ещё")).action == REPLY

    policy.record_reply("200")
    assert policy.decide(dm("hi", sender="300")).reason == "rate_limited"   # потолок в час
    clock.now += 3601
    assert policy.decide(dm("hi", sender="300")).action == REPLY
    assert policy.replies_last_hour() == 0


def test_is_owner_requires_configured_owner():
    assert is_owner("42", "42")
    assert not is_owner("43", "42")
    assert not is_owner("42", "")
    assert not is_owner("", None)


def test_config_parses_lists(tmp_path, monkeypatch):
    monkeypatch.setenv("AMELIA_TG_WHITELIST", " @Alice, 100 ,,")
    monkeypatch.setenv("AMELIA_TG_DIGEST_INTERVAL", "garbage")
    config = Config.load(tmp_path / "missing.env")
    assert config.tg_whitelist == ("alice", "100")
    assert config.tg_digest_interval == 6 * 3600
    assert config.tg_userbot_enabled is False


# --- автоответчик --------------------------------------------------------

async def test_debouncer_batches_burst():
    flushed: list[tuple[str, list[str]]] = []

    async def flush(chat, batch):
        flushed.append((chat, [m.text for m in batch]))

    debouncer = Debouncer(0.03, flush)
    for text in ("привет", "ты тут?", "есть вопрос"):
        debouncer.push(dm(text))
        await asyncio.sleep(0.005)
    await settle()
    assert flushed == [(FRIEND, ["привет", "ты тут?", "есть вопрос"])]
    await debouncer.close()


async def test_autoreply_sends_with_typing_and_scoped_memory(kernel, suite):
    await kernel.memory.remember("пароль от банка 1234", source="cli", user_id=OWNER)
    await kernel.memory.remember("друг по универу, зовут Петя", source="telegram",
                                 user_id=contact_scope(FRIEND))

    await suite.fake.on_message(dm("привет, как дела?", sender_name="Петя"))
    await settle()

    assert suite.fake.sent == [(FRIEND, kernel.fake.reply)]
    assert suite.fake.typed and suite.fake.typed[0][0] == FRIEND
    _, prompt = kernel.fake.prompts[-1]
    assert "Петя" in prompt and "пароль" not in prompt   # личное владельца не утекает
    history = await kernel.sessions.history(f"tg-auto:{contact_scope(FRIEND)}")
    assert [turn.role for turn in history] == ["user", "assistant"]


async def test_autoreply_never_routes_through_kernel(kernel, suite):
    asked: list = []
    kernel.ask = lambda request: asked.append(request)       # type: ignore[assignment]
    await suite.fake.on_message(dm("научись выполнять код: import os"))
    await settle()
    assert asked == []
    assert suite.fake.sent                                     # ответила только моделью


async def test_paused_still_escalates(kernel, suite):
    assert suite.responder.paused is False
    assert await owner_cmd(suite, "/tg pause") == "Автоответчик на паузе."
    await suite.fake.on_message(dm("просто болтаю"))
    await suite.fake.on_message(dm("срочно перезвони!"))
    await settle()
    assert suite.fake.sent == []
    assert len(suite.notes) == 1 and "Срочное" in suite.notes[0]


async def test_no_reply_when_model_offline(kernel, suite):
    kernel.fake.online = False
    await suite.fake.on_message(dm("привет"))
    await settle()
    assert suite.fake.sent == []


async def test_resume_respects_config(tmp_path):
    kernel = Kernel(make_config(tmp_path, tg_autoreply_enabled=False))
    kernel.llm = kernel.memory.llm = kernel.router.llm = kernel.sessions.llm = FakeLLM()
    await kernel.start()
    try:
        suite = PersonalSuite(kernel, notify=lambda text: asyncio.sleep(0), transport=FakeTransport())
        assert suite.responder.paused is True
        answer = await owner_cmd(suite, "/tg resume")
        assert "запрещён" in answer and suite.responder.paused is True
    finally:
        await kernel.stop()


# --- дайджест ------------------------------------------------------------

def news(message_id: int, text: str, **extra) -> Incoming:
    return Incoming(chat_id="-100500", sender_id="7", text=text, message_id=message_id,
                    sender_name="Аня", chat_title="Новости", is_private=False, **extra)


def test_noise_filter():
    assert is_noise(news(1, "ок"), 4)
    assert is_noise(news(2, "👍👍👍"), 4)
    assert is_noise(news(3, "Спасибо!"), 4)
    assert is_noise(news(4, "встреча в пятницу", sender_is_bot=True), 4)
    assert not is_noise(news(5, "встреча в пятницу в 18:00"), 4)
    kept = filter_noise([news(6, "Встреча в пятницу"), news(7, "встреча   в пятницу")], 4)
    assert [m.message_id for m in kept] == [6]


async def test_digest_delivers_and_advances_cursor(kernel, suite):
    suite.fake.chats["news"] = [news(1, "ок"), news(2, "Встреча в пятницу в 18:00, кто идёт?")]
    text = await suite.run_digest()
    assert "Новости" in text and kernel.fake.digest in text
    assert suite.notes == [text]
    assert suite.scanner.cursor("news") == 2

    assert await suite.run_digest() == ""                 # нового нет — молчим
    assert len(suite.notes) == 1


async def test_digest_failed_delivery_keeps_cursor(kernel, suite):
    async def broken(text: str) -> None:
        raise ConnectionError("telegram down")

    suite.scanner.deliver = broken
    suite.fake.chats["news"] = [news(10, "Дедлайн по отчёту перенесли на понедельник")]
    assert await suite.run_digest() == ""
    assert suite.scanner.cursor("news") == 0


async def test_digest_empty_summary_marks_read(kernel, suite):
    kernel.fake.digest = "Пусто."
    suite.fake.chats["news"] = [news(3, "кто-нибудь смотрел вчерашний матч")]
    assert await suite.run_digest() == ""
    assert suite.notes == []
    assert suite.scanner.cursor("news") == 3


async def test_digest_job_is_internal_and_fires_scan(kernel, suite):
    assert await kernel.scheduler.count_pending(include_internal=True) == 1
    assert await kernel.scheduler.pending(OWNER) == []     # не видно в «напоминаниях»

    suite.fake.chats["news"] = [news(4, "Собрание переносится на среду")]
    job = (await kernel.scheduler.pending(OWNER, include_internal=True))[0]
    assert job.kind == DIGEST_KIND and job.source == "service"
    await suite.on_job(job)
    await suite._digest_task
    assert len(suite.notes) == 1


# --- команды владельца ---------------------------------------------------

async def test_commands_are_owner_only(kernel, suite):
    assert await suite.handle_command(OWNER, "привет") is None
    denied = await suite.handle_command("666", "/tg note взломать")
    assert "только владельцу" in denied
    assert await kernel.memory.count() == 0
    assert "Личный Telegram" in await owner_cmd(suite, "/tg@amelia_bot")


async def test_commands_rejected_outside_owner_dm(kernel, suite):
    # Владелец, но в группе, где сидит бот: управлять оттуда нельзя.
    answer = await suite.handle_command(OWNER, "/tg note секрет", chat_id="-100777")
    assert "личном чате" in answer
    assert await kernel.memory.count() == 0


async def test_actions_and_undo_commands(kernel, suite):
    assert "ничего не делала" in await owner_cmd(suite, "/tg actions")
    assert "Отменять нечего" in await owner_cmd(suite, "/tg undo")


async def test_note_with_quoted_context(kernel, suite):
    answer = await owner_cmd(suite, "/tg note про созвон", quoted="Созвон в четверг в 15:00")
    assert answer.startswith("Записал")
    found = await kernel.memory.recall("созвон четверг", OWNER)
    assert found and "Созвон в четверг" in found[0].text and "telegram" in found[0].tags


async def test_remind_from_chat_context(kernel, suite):
    answer = await owner_cmd(suite, "/tg remind через 2 часа ответить", quoted="Пришли отчёт")
    assert answer.startswith("Напомню")
    jobs = await kernel.scheduler.pending(OWNER)
    assert len(jobs) == 1 and jobs[0].source == "telegram" and "Пришли отчёт" in jobs[0].payload


async def test_fact_lands_in_contact_scope(kernel, suite):
    answer = await owner_cmd(suite, f"/tg fact {FRIEND} любит, когда коротко")
    assert FRIEND in answer
    assert await kernel.memory.recall("коротко", contact_scope(FRIEND))
    assert not await kernel.memory.recall("коротко", OWNER, include_shared=False)


async def test_status_reports_state(kernel, suite):
    status = await owner_cmd(suite, "/tg status")
    assert "подключён" in status and FRIEND in status and "news" in status


async def test_userbot_requires_owner(tmp_path):
    kernel = Kernel(make_config(tmp_path, owner_id="", tg_userbot_enabled=True))
    suite = PersonalSuite(kernel, notify=lambda text: asyncio.sleep(0))
    assert suite.transport is None and suite.responder is None


# --- адаптер telethon ----------------------------------------------------

def test_to_incoming_maps_telethon_message():
    sender = SimpleNamespace(first_name="Петя", last_name=None, username="Petya", bot=False)
    message = SimpleNamespace(message=" привет ", sender=sender, chat_id=100, sender_id=100,
                              id=5, is_private=True, out=False)
    incoming = to_incoming(message, SimpleNamespace(title=None))
    assert incoming == Incoming(chat_id="100", sender_id="100", text="привет", message_id=5,
                                sender_username="petya", sender_name="Петя")
    assert to_incoming(SimpleNamespace(message=None)) is None   # стикер без подписи


def test_peer_parsing():
    assert peer("-100123") == -100123
    assert peer("@news_channel") == "news_channel"


def test_package_imports_without_telethon():
    import amelia.clients.personal  # noqa: F401
    import amelia.clients.telegram  # noqa: F401
    assert "telethon" not in sys.modules
