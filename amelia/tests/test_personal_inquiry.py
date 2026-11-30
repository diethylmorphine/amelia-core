"""Амелия не знает ответа: спрашивает владельца в боте, передаёт ответ собеседнику и запоминает.

Telegram и Ollama подменены: транспорт пишет в списки, модель отвечает по сценарию.
"""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from test_personal_summon import FRIEND, PostingTransport, mine, msg
from test_personal_telegram import OWNER, FakeLLM, make_config, owner_cmd, settle

from amelia.clients.personal.inquiry import HOLDING, drop_greeting, split_question
from amelia.clients.personal.responder import contact_scope
from amelia.clients.personal.suite import PersonalSuite
from amelia.core.kernel import Kernel

ASKING = "Уточню у владельца и напишу.\nВОПРОС ВЛАДЕЛЬЦУ: Согласен погулять завтра около 18?"


@pytest.fixture
async def kernel(tmp_path):
    # FRIEND в белом списке, автоответчик включён.
    kernel = Kernel(make_config(tmp_path, tg_digest_enabled=False, scheduler_enabled=False))
    kernel.llm = kernel.memory.llm = FakeLLM()
    kernel.llm.reply = ASKING
    await kernel.start()
    yield kernel
    await kernel.stop()


@pytest.fixture
async def setup(kernel, monkeypatch):
    monkeypatch.setattr(kernel, "ask", AsyncMock(side_effect=AssertionError("чужое в kernel.ask")))
    transport = PostingTransport()
    notify = AsyncMock()
    suite = PersonalSuite(kernel, notify, transport=transport, ask=AsyncMock())
    await suite.start()
    yield suite, transport, notify
    await suite.stop()


def owner_question(notify) -> str:
    texts = [call.args[0] for call in notify.await_args_list if "❓ Вопрос #" in call.args[0]]
    assert texts, "владельцу не пришёл вопрос"
    return texts[-1]


# --- разбор ответа модели -------------------------------------------------------

@pytest.mark.parametrize(("raw", "reply", "question"), [
    (ASKING, "Уточню у владельца и напишу.", "Согласен погулять завтра около 18?"),
    ("**Вопрос владельцу:** чем он занят?", HOLDING, "чем он занят?"),
    ("Просто ответ без вопроса.", "Просто ответ без вопроса.", ""),
    # Живая проверка: пометка посреди фразы и дважды — наружу не должно уйти ничего из неё.
    ("Здравствуйте, вопрос владельцу: будет ли он завтра в кафе в 14 часов? "
     "ВОПРОС ВЛАДЕЛЬЦУ: Планируете ли вы быть в кафе завтра в 14 часов?",
     HOLDING, "Планируете ли вы быть в кафе завтра в 14 часов?"),
    ("Вопрос владельцу: будет ли он завтра в кафе в 14 часов?\n"
     "ВОПРОС ВЛАДЕЛЬЦУ: Планируете ли вы быть в кафе завтра в 14 часов?",
     HOLDING, "Планируете ли вы быть в кафе завтра в 14 часов?"),
    ("Хороший вопрос! ВОПРОС ВЛАДЕЛЬЦУ: пойдёшь в кафе?", f"Хороший вопрос! {HOLDING}", "пойдёшь в кафе?"),
    ("Я задам вопрос владельцу и вернусь.", "Я задам вопрос владельцу и вернусь.", ""),
])
def test_split_question(raw, reply, question):
    assert split_question(raw) == (reply, question)


@pytest.mark.parametrize(("raw", "expected"), [
    ("Привет! Владелец сейчас занят.", "Владелец сейчас занят."),
    ("Здравствуйте, Аня! Передам.", "Передам."),
    ("Привет", "Привет"),                                       # нечего оставить — не трогаем
    ("Приветствую тему встречи", "Приветствую тему встречи"),
])
def test_drop_greeting(raw, expected):
    assert drop_greeting(raw) == expected


# --- полный круг через автоответчик ----------------------------------------------

async def test_unknown_answer_goes_to_owner_and_back(setup, kernel):
    suite, transport, notify = setup
    await transport.on_message(msg("я хотел предложить завтра выйти погулять около 18", message_id=7))
    await settle()

    (holding,) = transport.posted
    assert holding["text"] == "Уточню у владельца и напишу."      # служебная строка не видна
    question = owner_question(notify)
    assert "Согласен погулять завтра около 18?" in question
    assert "погулять около 18" in question

    prompts_before = len(kernel.llm.prompts)
    result = await suite.handle_owner_reply(OWNER, "да, в 18 у парка", quoted=question, chat_id=OWNER)
    assert "передала" in result

    answer = transport.posted[-1]
    assert answer["text"] == "да, в 18 у парка"                 # дословно, модель не пересказывает
    assert answer["reply_to"] == 7 and answer["signature"] == "by amelia-core"
    assert len(kernel.llm.prompts) == prompts_before

    memories = await kernel.memory.recall("погулять 18 парка", contact_scope(FRIEND), limit=5)
    assert any("да, в 18 у парка" in memory.text for memory in memories)

    again = await suite.handle_owner_reply(OWNER, "нет", quoted=question, chat_id=OWNER)
    assert "уже ответили" in again and len(transport.posted) == 2


async def test_saved_answer_is_used_next_time(setup, kernel):
    suite, transport, notify = setup
    await transport.on_message(msg("а он чем занят?", message_id=7))
    await settle()
    kernel.llm.reply = "Он на работе до вечера."
    await suite.handle_owner_reply(OWNER, "на работе до 19", quoted=owner_question(notify), chat_id=OWNER)

    await transport.on_message(msg("а до скольки он занят на работе?", message_id=8))
    await settle(0.2)
    assert "на работе до 19" in kernel.llm.prompts[-1][1]           # ответ владельца в памяти чата


async def test_only_owner_in_bot_chat_can_answer(setup, kernel):
    suite, transport, notify = setup
    await transport.on_message(msg("а он чем занят?", message_id=7))
    await settle()
    question = owner_question(notify)
    assert await suite.handle_owner_reply(FRIEND, "врать", quoted=question, chat_id=FRIEND) is None
    assert await suite.handle_owner_reply(OWNER, "врать", quoted=question, chat_id="-100") is None
    assert await suite.handle_owner_reply(OWNER, "/tg status", quoted=question, chat_id=OWNER) is None
    assert await suite.handle_owner_reply(OWNER, "просто текст", quoted="другое", chat_id=OWNER) is None
    assert len(transport.posted) == 1


async def test_answer_command_and_listing(setup, kernel):
    suite, transport, _ = setup
    await transport.on_message(msg("а он чем занят?", message_id=7))
    await settle()
    listing = await owner_cmd(suite, "/tg asks")
    assert "#1" in listing and "Согласен погулять" in listing

    kernel.llm.reply = "Передаю: он занят до вечера."
    assert "передала" in await owner_cmd(suite, "/tg answer 1 занят до вечера")
    assert await owner_cmd(suite, "/tg asks") == "Открытых вопросов к вам нет."
    assert "Формат" in await owner_cmd(suite, "/tg answer x")


async def test_same_question_is_not_repeated(setup, kernel):
    _, transport, notify = setup
    await transport.on_message(msg("а он чем занят?", message_id=7))
    await settle()
    await transport.on_message(msg("ну так что?", message_id=8))
    await settle(0.2)
    asked = [call for call in notify.await_args_list if "❓ Вопрос #" in call.args[0]]
    assert len(asked) == 1


async def test_repeated_greeting_is_dropped_in_ongoing_chat(setup, kernel):
    _, transport, _ = setup
    kernel.llm.reply = "Привет! Как я могу помочь?"
    await transport.on_message(msg("привет", message_id=1))
    await settle()
    kernel.llm.reply = "Привет! Владелец сейчас занят."
    await transport.on_message(msg("а он чем занят?", message_id=2))
    await settle(0.2)
    assert transport.posted[0]["text"] == "Привет! Как я могу помочь?"
    assert transport.posted[1]["text"] == "Владелец сейчас занят."


# --- планы из вопроса — в календарь по кнопке ---------------------------------------

async def test_answered_plan_is_offered_to_calendar(setup, kernel):
    suite, transport, notify = setup
    await transport.on_message(msg("салам брат, давай завтра в бильярд около 7 вечера", message_id=7))
    await settle()
    await suite.handle_owner_reply(OWNER, "да можно, позови кого то еще",
                                   quoted=owner_question(notify), chat_id=OWNER)

    text, buttons = suite._ask.await_args.args
    assert "19:00" in text and "бильярд" in text.lower() and "Салам" not in text
    assert [data for _, data in buttons] == ["tg:qevent_add:1", "tg:qevent_skip:1"]

    added = await suite.handle_callback(OWNER, "tg:qevent_add:1", chat_id=OWNER)
    assert "Добавила в календарь" in added and "19:00" in added and "весь день" not in added
    assert "уже обработано" in await suite.handle_callback(OWNER, "tg:qevent_add:1", chat_id=OWNER)
    assert "только владельцу" in await suite.handle_callback(FRIEND, "tg:qevent_skip:1", chat_id=FRIEND)


async def test_question_about_plans_is_not_offered_to_calendar(setup, kernel):
    suite, transport, notify = setup
    await owner_cmd(suite, f"/tg grant {FRIEND}")
    await transport.on_message(msg("<3 Amelia что у него по планам на завтра?", message_id=7))
    await settle()
    await suite.handle_owner_reply(OWNER, "бильярд в 19", quoted=owner_question(notify), chat_id=OWNER)
    suite._ask.assert_not_awaited()                              # ни «весь день», ни «<3 Amelia» в названии


@pytest.mark.parametrize("via_trigger", [False, True])
async def test_formula_without_letters_is_answered_in_russian(setup, kernel, via_trigger):
    suite, transport, _ = setup
    languages: list[str | None] = []
    complete = kernel.llm.complete

    async def recording(prompt, system=None, on_token=None, language=None):
        languages.append(language)
        return await complete(prompt, system=system, on_token=on_token, language=language)

    kernel.llm.complete = recording
    if via_trigger:
        await owner_cmd(suite, f"/tg grant {FRIEND}")
    text = "<3 Amelia 2+424-42-563+5643-x=32" if via_trigger else "2+424-42-563+5643-x=32"
    await transport.on_message(msg(text, message_id=7))
    await settle()
    assert languages == ["ru"]


async def test_no_calendar_offer_without_date(setup, kernel):
    suite, transport, notify = setup
    await transport.on_message(msg("а он чем занят?", message_id=7))
    await settle()
    await suite.handle_owner_reply(OWNER, "работаю", quoted=owner_question(notify), chat_id=OWNER)
    suite._ask.assert_not_awaited()


# --- «<3 Amelia» тоже спрашивает владельца ---------------------------------------

async def test_summoned_amelia_asks_owner_too(setup, kernel):
    suite, transport, notify = setup
    transport.add(FRIEND, msg("а во сколько он завтра свободен?", message_id=10))
    await transport.on_message(mine("<3 Amelia", reply_to_id=10, message_id=11))
    await settle()
    question = owner_question(notify)
    assert "во сколько он завтра свободен" in question

    kernel.llm.reply = "Он свободен после 17."
    await suite.handle_owner_reply(OWNER, "после 17", quoted=question, chat_id=OWNER)
    assert transport.posted[-1]["reply_to"] == 10
