from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, call

import pytest
from test_personal_telegram import OWNER, FakeLLM, FakeTransport, dm, make_config, owner_cmd, settle

from amelia.clients.personal import userbot
from amelia.clients.personal.responder import contact_scope
from amelia.clients.personal.suite import PersonalSuite
from amelia.core.kernel import Kernel

STRANGER = "200"


@pytest.fixture
async def kernel(tmp_path):
    kernel = Kernel(make_config(tmp_path, tg_digest_enabled=False, scheduler_enabled=False))
    kernel.llm = kernel.memory.llm = FakeLLM()
    await kernel.start()
    yield kernel
    await kernel.stop()


async def test_approval_after_suite_restart_replays_batch_once(kernel):
    ask = AsyncMock()
    transport = FakeTransport()
    suite = PersonalSuite(kernel, AsyncMock(), transport=transport, ask=ask)
    await suite.start()
    try:
        await transport.on_message(dm("первое сообщение", sender=STRANGER))
        await transport.on_message(dm("второе сообщение", sender=STRANGER))
        await transport.on_message(dm("третье сообщение", sender=STRANGER))
        ask.assert_awaited_once()
        assert transport.sent == [] and kernel.llm.prompts == []
    finally:
        await suite.stop()

    suite = PersonalSuite(kernel, AsyncMock(), transport=transport)
    await suite.start()
    try:
        for _ in range(2):
            await suite.handle_callback(OWNER, f"tg:allow:{STRANGER}", chat_id=OWNER)
        await settle()
        assert transport.sent == [(STRANGER, kernel.llm.reply)]
        assert len(kernel.llm.prompts) == 1
        assert "первое сообщение\nвторое сообщение\nтретье сообщение" in kernel.llm.prompts[0][1]
    finally:
        await suite.stop()


@pytest.mark.parametrize("action", ["deny", "pause"])
async def test_replay_respects_owner_decision(kernel, action):
    transport = FakeTransport()
    suite = PersonalSuite(kernel, AsyncMock(), transport=transport)
    await suite.start()
    try:
        await transport.on_message(dm("жду решения", sender=STRANGER))
        command = "/tg pause" if action == "pause" else f"/tg deny {STRANGER}"
        await owner_cmd(suite, command)
        await owner_cmd(suite, f"/tg allow {STRANGER}")
        await settle()
        assert transport.sent == [] and kernel.llm.prompts == []
    finally:
        await suite.stop()


@pytest.mark.parametrize("action", ["deny", "pause"])
async def test_decision_during_flood_wait_prevents_retry(kernel, monkeypatch, action):
    class FloodWaitError(Exception):
        seconds = 17

    monkeypatch.setitem(sys.modules, "telethon.errors", SimpleNamespace(FloodWaitError=FloodWaitError))
    real_transport = userbot.TelethonUserbot(kernel.config)
    real_transport.client = SimpleNamespace(
        send_message=AsyncMock(side_effect=[FloodWaitError(), None]),
    )
    transport = FakeTransport()
    transport.send_guarded = real_transport.send_guarded
    suite = PersonalSuite(kernel, AsyncMock(), transport=transport)

    async def sleep(seconds):
        assert seconds == 17
        command = "/tg pause" if action == "pause" else f"/tg deny {STRANGER}"
        await owner_cmd(suite, command)

    monkeypatch.setattr(userbot, "asyncio", SimpleNamespace(sleep=sleep))
    await suite.start()
    try:
        await transport.on_message(dm("жду решения", sender=STRANGER))
        await owner_cmd(suite, f"/tg allow {STRANGER}")
        await settle()
        assert real_transport.client.send_message.await_args_list == [call(int(STRANGER), kernel.llm.reply)]
        turns = await kernel.sessions.history(f"tg-auto:{contact_scope(STRANGER)}")
        assert [turn.role for turn in turns] == ["user"]
    finally:
        await suite.stop()


async def test_allow_by_username_discards_expired_messages(kernel):
    transport = FakeTransport()
    transport.resolve_chat_id = AsyncMock(return_value=STRANGER)
    suite = PersonalSuite(kernel, AsyncMock(), transport=transport)
    await suite.start()
    try:
        sent_at = datetime.now(timezone.utc) - timedelta(hours=13)
        await transport.on_message(dm("давний вопрос", sender=STRANGER, sent_at=sent_at))
        answer = await owner_cmd(suite, "/tg allow @Guest")
        assert "Старые сообщения оставлены без ответа" in answer
        assert suite.registry.status(STRANGER) == "allowed"
        transport.resolve_chat_id.assert_awaited_once_with("guest")
        await settle()
        assert transport.sent == [] and kernel.llm.prompts == []
    finally:
        await suite.stop()


async def test_pending_batch_survives_allow_while_userbot_is_stopped(kernel):
    transport = FakeTransport()
    suite = PersonalSuite(kernel, AsyncMock(), transport=transport)
    await suite.start()
    await transport.on_message(dm("жду решения", sender=STRANGER))
    await suite.stop()
    answer = await owner_cmd(suite, f"/tg allow {STRANGER}")
    assert f"Повтори /tg allow {STRANGER}" in answer
    await suite.start()
    try:
        await owner_cmd(suite, f"/tg allow {STRANGER}")
        await settle()
        assert transport.sent == [(STRANGER, kernel.llm.reply)]
    finally:
        await suite.stop()
