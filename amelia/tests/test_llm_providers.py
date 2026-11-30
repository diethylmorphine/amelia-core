from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from amelia.config import Config
from amelia.core.kernel import Kernel
from amelia.core.llm.ollama import OllamaProvider
from amelia.core.llm.openai_compat import OpenAICompatibleProvider


def sse_frame(chunk: dict) -> bytes:
    return b"data: " + json.dumps(chunk).encode() + b"\n\n"


@pytest.fixture
async def model_server():
    state = SimpleNamespace(online=True, requests=[])

    async def handle(reader, writer):
        try:
            headers = (await reader.readuntil(b"\r\n\r\n")).decode().splitlines()
            _, path, _ = headers[0].split()
            length = next((int(header.split(":", 1)[1]) for header in headers[1:]
                           if header.lower().startswith("content-length:")), 0)
            payload = json.loads(await reader.readexactly(length)) if length else {}
            state.requests.append((path, payload))
            status = "200 OK"
            content_type = "application/json"
            if path == "/v1/models":
                status = "200 OK" if state.online else "503 Service Unavailable"
                body = json.dumps({"data": [{"id": "lm-model"}]}).encode()
            elif path == "/v1/chat/completions" and payload["stream"]:
                content_type = "text/event-stream"
                pieces = ["<th", "ink>скрыто<", "/thi", "nk>Видимый ", "ответ"]
                body = sse_frame({"choices": [{"delta": {"reasoning_content": "секрет"}}]})
                body += b"".join(sse_frame({"choices": [{"delta": {"content": piece}}]})
                                 for piece in pieces)
                body += sse_frame({"choices": []}) + b"data: [DONE]\n\n"
            elif path == "/v1/chat/completions":
                body = json.dumps({
                    "choices": [{"message": {"content": "<think>隐藏</think>Готово"}}],
                }).encode()
            elif path == "/v1/embeddings":
                body = b'{"data":[{"embedding":[0.25,0.5]}]}'
            elif path == "/api/chat":
                body = b'{"message":{"content":"Ollama"}}'
            elif path == "/api/embeddings":
                body = b'{"embedding":[0.75,1.0]}'
            else:
                status = "404 Not Found"
                body = b"{}"
            writer.write(
                f"HTTP/1.1 {status}\r\nContent-Type: {content_type}\r\n"
                f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode() + body
            )
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    async with await asyncio.start_server(handle, "127.0.0.1", 0) as server:
        state.url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
        yield state


async def test_openai_completion_and_embeddings(model_server):
    provider = OpenAICompatibleProvider(
        model_server.url + "/v1", "lm-model", "lm-embed", options={"temperature": 0.3, "min_p": 0.05},
    )
    assert await provider.complete("Запрос", system="Роль", language="ru") == "Готово"
    assert await provider.embed("Текст") == [0.25, 0.5]
    chat, embed = model_server.requests
    assert chat[0] == "/v1/chat/completions"
    assert chat[1]["model"] == "lm-model" and chat[1]["temperature"] == 0.3
    assert "min_p" not in chat[1] and "Роль" in chat[1]["messages"][0]["content"]
    assert embed == ("/v1/embeddings", {"model": "lm-embed", "input": "Текст"})


async def test_openai_stream_filters_thinking_before_callbacks(model_server):
    provider = OpenAICompatibleProvider(model_server.url + "/v1", "lm-model", "lm-embed")
    output = AsyncMock()
    result = await provider.complete("Запрос", on_token=output, language="ru")
    assert result == "Видимый ответ"
    assert "".join(call.args[0] for call in output.await_args_list) == result


async def test_openai_probe_cache_and_recovery(model_server):
    provider = OpenAICompatibleProvider(model_server.url + "/v1", "lm-model", "lm-embed")
    model_server.online = False
    assert not await provider.available()
    model_server.online = True
    assert not await provider.available()
    assert await provider.available(recheck=True)
    assert [path for path, _ in model_server.requests] == ["/v1/models"] * 2


async def test_kernel_can_keep_embeddings_in_ollama(model_server):
    kernel = Kernel(Config(
        llm_provider="openai", llm_url=model_server.url + "/v1", llm_model="lm-model",
        embed_provider="ollama", ollama_url=model_server.url, embed_model="bge-m3",
    ))
    assert isinstance(kernel.llm, OpenAICompatibleProvider)
    assert type(kernel.memory.llm) is OllamaProvider
    assert await kernel.llm.complete("Запрос") == "Готово"
    assert await kernel.llm.embed("Запрос") == [0.75, 1.0]
    assert model_server.requests[-1] == ("/api/embeddings", {"model": "bge-m3", "prompt": "Запрос"})


@pytest.mark.parametrize("configured", [None, "16384"])
async def test_ollama_num_ctx_is_sent(model_server, monkeypatch, tmp_path, configured):
    monkeypatch.setenv("AMELIA_OLLAMA_URL", model_server.url)
    for key in ("AMELIA_LLM_PROVIDER", "AMELIA_LLM_URL", "AMELIA_EMBED_PROVIDER", "AMELIA_LLM_NUM_CTX"):
        monkeypatch.delenv(key, raising=False)
    if configured is not None:
        monkeypatch.setenv("AMELIA_LLM_NUM_CTX", configured)
    kernel = Kernel(Config.load(tmp_path / ".env"))
    assert type(kernel.llm) is OllamaProvider
    assert kernel.memory.llm is kernel.llm
    assert await kernel.llm.complete("Запрос") == "Ollama"
    assert model_server.requests[-1][1]["options"]["num_ctx"] == int(configured or "8192")


def test_timeout_is_applied_to_both_providers(monkeypatch, tmp_path):
    monkeypatch.setenv("AMELIA_LLM_PROVIDER", "openai")
    monkeypatch.setenv("AMELIA_EMBED_PROVIDER", "ollama")
    monkeypatch.setenv("AMELIA_LLM_TIMEOUT", "300")
    kernel = Kernel(Config.load(tmp_path / ".env"))
    assert kernel.llm.timeout == kernel.memory.llm.timeout == 300
