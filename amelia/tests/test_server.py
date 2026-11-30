"""Серверный слой отделён от ядра: на ПК он не стартует, в service — стартует."""

from __future__ import annotations

import asyncio
import socket

import pytest

from amelia.config import Config
from amelia.core.kernel import Kernel
from amelia.server.health import Health, sd_notify
from amelia.server.service import ServiceClient


class OfflineLLM:
    async def available(self, recheck: bool = False) -> bool:
        return False

    async def complete(self, prompt, system=None, on_token=None, language=None) -> str:
        return ""

    async def embed(self, text: str) -> list[float]:
        return []


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def port_open(port: int) -> bool:
    with socket.socket() as sock:
        sock.settimeout(0.5)
        return sock.connect_ex(("127.0.0.1", port)) == 0


async def start_kernel(tmp_path, **overrides) -> Kernel:
    config = Config(db_path=tmp_path / "t.db", vault_path=tmp_path / "v",
                    scheduler_tick=0.1, **overrides)
    kernel = Kernel(config)
    kernel.llm = kernel.memory.llm = kernel.router.llm = kernel.sessions.llm = OfflineLLM()
    await kernel.start()
    return kernel


@pytest.fixture
async def kernel(tmp_path):
    kernel = await start_kernel(tmp_path, health_port=0)
    yield kernel
    await kernel.stop()


def test_desktop_defaults_have_no_server_extras():
    config = Config()
    assert config.upkeep_enabled is False


def test_load_without_env_file_gives_real_defaults(monkeypatch, tmp_path):
    """Чистый ПК без .env: раньше вместо адреса Ollama приходил дескриптор слота."""
    for key in ("AMELIA_OLLAMA_URL", "AMELIA_LLM_MODEL", "AMELIA_EMBED_MODEL",
                "AMELIA_DB_PATH", "AMELIA_VAULT_PATH", "AMELIA_TG_SESSION", "AMELIA_UPKEEP_ENABLED"):
        monkeypatch.delenv(key, raising=False)
    config = Config.load(env_file=tmp_path / "missing.env")
    assert config.ollama_url == "http://localhost:11434"
    assert config.llm_model == "qwen2.5:7b" and config.embed_model == "bge-m3"
    assert config.db_path.name == "amelia.db" and config.tg_session_path.name == "userbot"
    assert config.upkeep_enabled is False
    Kernel(config)                                       # не падает на конструкторе


async def test_kernel_alone_opens_no_port(tmp_path):
    port = free_port()
    kernel = await start_kernel(tmp_path, health_port=port)
    try:
        assert not hasattr(kernel, "health")
        assert not port_open(port)                     # cli и telegram не слушают сеть
        assert await kernel.scheduler.count_pending(include_internal=True) == 0  # нет ночной задачи
    finally:
        await kernel.stop()


async def test_service_starts_and_stops_health(tmp_path):
    port = free_port()
    kernel = await start_kernel(tmp_path, health_port=port)
    task = asyncio.create_task(ServiceClient(kernel).run())
    try:
        for _ in range(50):
            if port_open(port):
                break
            await asyncio.sleep(0.02)
        assert port_open(port)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await kernel.stop()
    assert not port_open(port)


async def test_upkeep_is_scheduled_only_when_enabled(tmp_path):
    kernel = await start_kernel(tmp_path, health_port=0, upkeep_enabled=True)
    try:
        assert await kernel.scheduler.count_pending(include_internal=True) == 1
    finally:
        await kernel.stop()


async def test_health_snapshot_reports_state(kernel):
    snapshot = await Health(kernel, port=0).snapshot()
    assert snapshot["status"] == "ok"
    assert snapshot["modules"] >= 6
    assert "jobs_pending" in snapshot


def test_sd_notify_is_silent_outside_systemd(monkeypatch):
    monkeypatch.delenv("NOTIFY_SOCKET", raising=False)
    assert sd_notify("READY=1") is False
