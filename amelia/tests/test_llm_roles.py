from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest
from test_personal_telegram import OWNER, FakeLLM, make_config, owner_cmd

from amelia.clients.personal.suite import PersonalSuite
from amelia.config import LLM_ROLES, Config
from amelia.core.context import Request
from amelia.core.kernel import Kernel
from amelia.core.llm.ollama import OllamaProvider
from amelia.core.llm.openai_compat import OpenAICompatibleProvider
from amelia.server.health import Health


def test_roles_without_override_follow_current_kernel_llm():
    kernel = Kernel(Config())
    assert all(kernel.llm_for(role) is kernel.llm for role in LLM_ROLES)
    fake = FakeLLM()
    kernel.llm = fake
    assert all(kernel.llm_for(role) is fake for role in LLM_ROLES)


@pytest.mark.parametrize(
    ("backend", "provider_type"),
    [("ollama", OllamaProvider), ("openai", OpenAICompatibleProvider)],
)
def test_equal_role_models_reuse_provider(monkeypatch, tmp_path, backend, provider_type):
    for role in LLM_ROLES:
        monkeypatch.delenv(f"AMELIA_LLM_MODEL_{role.upper()}", raising=False)
    monkeypatch.setenv("AMELIA_LLM_PROVIDER", backend)
    monkeypatch.setenv("AMELIA_LLM_MODEL", "default")
    monkeypatch.setenv("AMELIA_LLM_MODEL_FORGE", " big ")
    monkeypatch.setenv("AMELIA_LLM_MODEL_TG_TIMELINE", "big")
    monkeypatch.setenv("AMELIA_LLM_MODEL_SESSION", "default")
    kernel = Kernel(Config.load(tmp_path / ".env"))
    forge = kernel.llm_for("forge")
    assert type(forge) is provider_type
    assert forge is kernel.llm_for("tg_timeline")
    assert forge.model == "big"
    assert forge is not kernel.llm
    assert kernel.llm_for("router") is kernel.llm_for("session") is kernel.llm


async def test_distinct_models_share_endpoint_probe(monkeypatch):
    kernel = Kernel(Config(llm_role_models={"chat": "small", "forge": "big"}))
    probe = Mock()
    monkeypatch.setattr(OllamaProvider, "_probe", probe)
    providers = [kernel.llm, kernel.llm_for("chat"), kernel.llm_for("forge")]
    assert await asyncio.gather(*(provider.available() for provider in providers)) == [True] * 3
    probe.assert_called_once()
    assert await kernel.router.llm.available(recheck=True)
    assert probe.call_count == 2


async def test_router_and_session_use_configured_models(tmp_path, monkeypatch):
    kernel = Kernel(make_config(tmp_path, scheduler_enabled=False, session_window=1,
                                session_compact_after=2,
                                llm_role_models={"router": "router-model", "session": "session-model"}))
    kernel.llm = kernel.memory.llm = FakeLLM()
    router = kernel.llm_for("router")
    session = kernel.llm_for("session")
    for provider, answer in [(router, "chat"), (session, "Краткая сводка")]:
        monkeypatch.setattr(provider, "available", AsyncMock(return_value=True))
        monkeypatch.setattr(provider, "complete", AsyncMock(return_value=answer))
    await kernel.start()
    try:
        await kernel.router.resolve(Request(text="абракадабра", user_id=OWNER))
        router.complete.assert_awaited_once()
        await kernel.sessions.append("диалог", "user", "вопрос")
        await kernel.sessions.append("диалог", "assistant", "ответ")
        assert await kernel.sessions.maybe_compact("диалог")
        session.complete.assert_awaited_once()
        assert await kernel.sessions.summary("диалог") == "Краткая сводка"
        assert kernel.llm.prompts == []
    finally:
        await kernel.stop()


async def test_status_outputs_report_role_models(tmp_path):
    kernel = Kernel(make_config(tmp_path, scheduler_enabled=False,
                                llm_role_models={"tg_timeline": "chronicle"}))
    kernel.llm = kernel.memory.llm = FakeLLM()
    await kernel.start()
    try:
        suite = PersonalSuite(kernel, AsyncMock())
        response = await kernel.ask(Request(text="статус", user_id=OWNER))
        assert "tg_timeline=chronicle" in response.text
        assert "tg_timeline=chronicle" in await owner_cmd(suite, "/tg status")
        health = await Health(kernel, "127.0.0.1", 0).snapshot()
        assert health["models_by_role"]["tg_timeline"] == "chronicle"
    finally:
        await kernel.stop()
