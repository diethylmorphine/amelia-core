from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest
from test_personal_telegram import FRIEND, OWNER, FakeLLM, FakeTransport, dm, make_config, owner_cmd

from amelia.clients.personal.suite import PersonalSuite
from amelia.core.kernel import Kernel
from amelia.modules.calendar.dates import EventDraft


@pytest.fixture
async def calendar_suite(tmp_path):
    config = make_config(tmp_path, scheduler_enabled=False, tg_digest_enabled=False,
                         calendar_path=tmp_path / "calendar.ics")
    kernel = Kernel(config)
    kernel.llm = kernel.memory.llm = FakeLLM()
    kernel.ask = AsyncMock(side_effect=AssertionError("Календарь не должен идти через kernel.ask"))
    kernel.llm.complete = AsyncMock()
    await kernel.start()
    transport = FakeTransport()
    ask = AsyncMock()
    suite = PersonalSuite(kernel, AsyncMock(), transport=transport, ask=ask)
    await suite.start()
    try:
        yield kernel, suite, transport, ask
    finally:
        await suite.stop()
        await kernel.stop()


async def test_event_from_owner_reply_saves_and_schedules(calendar_suite):
    kernel, suite, _, _ = calendar_suite
    quoted = "Встреча с Аней завтра в 15 на 2 часа"
    assert "Добавила в календарь" in await owner_cmd(suite, "/tg event", quoted=quoted)
    event, = kernel.modules.by_name("calendar").store.everything()
    assert event.user_id == OWNER and event.chat_id == OWNER
    assert event.title == "Встреча с Аней"
    job, = await kernel.scheduler.pending(OWNER)
    assert job.source == "telegram" and job.meta["chat_id"] == OWNER
    kernel.llm.complete.assert_not_awaited()


@pytest.mark.parametrize("accept", [True, False])
async def test_meeting_requires_owner_private_callback_and_is_decided_once(calendar_suite, accept):
    kernel, suite, transport, ask = calendar_suite
    quote = "Встречаемся завтра в 15 в кафе"
    transport.chats[FRIEND] = [dm(quote, message_id=1, sent_at=datetime.now(timezone.utc))]
    kernel.llm.complete.return_value = json.dumps({
        "summary": "вы договорились встретиться", "facts": [], "meeting_quote": quote,
    })
    await owner_cmd(suite, f"/tg parse {FRIEND}")
    await suite._parse_task
    store = kernel.modules.by_name("calendar").store
    assert store.everything() == []
    text, buttons = ask.await_args.args
    assert "Встреча из хроники" in text and [label for label, _ in buttons] == ["В календарь", "Не надо"]
    action = buttons[0 if accept else 1][1]
    add_action = buttons[0][1]
    assert "только владельцу" in await suite.handle_callback(FRIEND, add_action, chat_id=FRIEND)
    assert "личном чате" in await suite.handle_callback(OWNER, add_action, chat_id="-100500")
    assert store.everything() == []
    expected = "Добавила в календарь" if accept else "Встречу пропустила"
    assert expected in await suite.handle_callback(OWNER, action, chat_id=OWNER)
    assert "уже обработано" in await suite.handle_callback(OWNER, add_action, chat_id=OWNER)
    assert len(store.everything()) == int(accept)


@pytest.mark.parametrize("message", ["Ещё не договорились", "Предвстреча завтра в 15"])
async def test_unverified_meeting_quote_does_not_offer_button(calendar_suite, message):
    kernel, suite, transport, ask = calendar_suite
    transport.chats[FRIEND] = [
        dm(message, message_id=1, sent_at=datetime.now(timezone.utc)),
    ]
    kernel.llm.complete.return_value = '{"summary":"обсуждение","meeting_quote":"встреча завтра в 15"}'
    await owner_cmd(suite, f"/tg parse {FRIEND}")
    await suite._parse_task
    ask.assert_not_awaited()


async def test_expired_meeting_is_closed_on_first_click(calendar_suite):
    kernel, suite, _, _ = calendar_suite
    now = datetime.now(timezone.utc)
    await suite._ask_meeting(8, EventDraft("Прошедшая встреча", now - timedelta(hours=2),
                                          now - timedelta(hours=1)))
    button = "tg:event_add:8"
    assert "уже прошло" in await suite.handle_callback(OWNER, button, chat_id=OWNER)
    assert "уже обработано" in await suite.handle_callback(OWNER, button, chat_id=OWNER)
    assert kernel.modules.by_name("calendar").store.everything() == []
