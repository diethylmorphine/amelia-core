from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from test_personal_telegram import FRIEND, FakeLLM, FakeTransport, make_config, owner_cmd

from amelia.clients.personal.responder import contact_scope
from amelia.clients.personal.suite import PersonalSuite
from amelia.clients.personal.userbot import TelethonUserbot
from amelia.core.kernel import Kernel


@pytest.fixture
async def kernel(tmp_path):
    kernel = Kernel(make_config(tmp_path, tg_digest_enabled=False, scheduler_enabled=False))
    kernel.llm = kernel.memory.llm = FakeLLM()
    await kernel.start()
    yield kernel
    await kernel.stop()


async def test_username_fact_uses_numeric_chat_scope(kernel):
    transport = FakeTransport()
    transport.resolve_chat_id = AsyncMock(return_value=FRIEND)
    suite = PersonalSuite(kernel, AsyncMock(), transport=transport)
    await suite.start()
    try:
        answer = await owner_cmd(suite, "/tg fact @Anya любит пирожные")
        assert f"Запомнила для {FRIEND}" in answer
        transport.resolve_chat_id.assert_awaited_once_with("anya")
        assert await kernel.memory.recall("пирожные", contact_scope(FRIEND), include_shared=False)
        assert not await kernel.memory.recall("пирожные", contact_scope("anya"), include_shared=False)
    finally:
        await suite.stop()


async def test_failed_lookup_does_not_store_a_fact(kernel):
    transport = FakeTransport()
    transport.resolve_chat_id = AsyncMock(side_effect=ValueError("unknown username"))
    suite = PersonalSuite(kernel, AsyncMock(), transport=transport)
    await suite.start()
    try:
        answer = await owner_cmd(suite, "/tg fact @unknown пробный факт")
        assert "Не удалось найти чат @unknown" in answer
        assert await kernel.memory.count() == 0
    finally:
        await suite.stop()


async def test_numeric_fact_works_without_userbot(kernel):
    suite = PersonalSuite(kernel, AsyncMock())
    assert "нужен подключённый userbot" in await owner_cmd(suite, "/tg fact @anya факт")
    assert "Запомнила для 100" in await owner_cmd(suite, "/tg fact 100 любит пирожные")
    assert await kernel.memory.recall("пирожные", contact_scope("100"), include_shared=False)


async def test_telethon_resolver_uses_marked_peer_id(tmp_path):
    transport = TelethonUserbot(make_config(tmp_path))
    entity = object()
    transport.client = SimpleNamespace(
        get_entity=AsyncMock(return_value=entity), get_peer_id=AsyncMock(return_value=-1000000000123),
    )
    assert await transport.resolve_chat_id("@channel") == "-1000000000123"
    transport.client.get_entity.assert_awaited_once_with("channel")
    transport.client.get_peer_id.assert_awaited_once_with(entity)
