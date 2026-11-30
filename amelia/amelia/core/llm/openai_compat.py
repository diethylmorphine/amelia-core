"""OpenAI-совместимый HTTP API локального сервера модели."""

from __future__ import annotations

import json
import logging

from .. import lang
from .ollama import OllamaProvider

log = logging.getLogger(__name__)
CHAT_PATH = "/chat/completions"


class _ThinkingFilter:
    """Убирает блоки рассуждений даже при разрыве тега между фрагментами."""

    def __init__(self) -> None:
        self.hidden = False
        self.pending = ""

    def feed(self, text: str) -> str:
        self.pending += text
        visible = []
        while self.pending:
            marker = "</think>" if self.hidden else "<think>"
            lowered = self.pending.lower()
            index = lowered.find(marker)
            if index >= 0:
                if not self.hidden:
                    visible.append(self.pending[:index])
                self.pending = self.pending[index + len(marker):]
                self.hidden = not self.hidden
                continue
            keep = next(
                (size for size in range(len(marker) - 1, 0, -1) if lowered.endswith(marker[:size])),
                0,
            )
            end = len(self.pending) - keep
            if not self.hidden:
                visible.append(self.pending[:end])
            self.pending = self.pending[end:]
            break
        return "".join(visible)


class OpenAICompatibleProvider(OllamaProvider):
    models_path = "/models"

    def _chat_payload(self, messages: list[dict], *, stream: bool) -> dict:
        return {
            "model": self.model, "messages": messages, "stream": stream,
            **{key: self.options[key] for key in ("temperature", "top_p") if key in self.options},
        }

    async def _once(self, prompt: str, system: str | None) -> str:
        messages = ([{"role": "system", "content": system}] if system else []) + [
            {"role": "user", "content": prompt}
        ]
        try:
            data = await self._apost(CHAT_PATH, self._chat_payload(messages, stream=False))
            content = data["choices"][0]["message"]["content"] or ""
            return lang.strip_thinking(content).strip()
        except Exception:
            log.exception("Ошибка генерации OpenAI-совместимого сервера")
            self._checked_at = 0.0
            return ""

    async def _stream(self, messages: list[dict], on_token) -> str:
        return await self._stream_http(CHAT_PATH, self._chat_payload(messages, stream=True), on_token)

    def _stream_pieces(self, response):
        thinking = _ThinkingFilter()
        for line in response:
            if not line.startswith(b"data:"):
                continue
            payload = line[5:].strip()
            if payload == b"[DONE]":
                break
            if not payload:
                continue
            chunk = json.loads(payload)
            if "error" in chunk:
                raise RuntimeError("Сервер вернул ошибку в потоке")
            choices = chunk.get("choices") or []
            if choices:
                piece = thinking.feed(choices[0].get("delta", {}).get("content") or "")
                if piece:
                    yield piece
        if thinking.pending and not thinking.hidden:
            yield thinking.pending

    async def _embed(self, text: str) -> list[float]:
        try:
            data = await self._apost("/embeddings", {"model": self.embed_model, "input": text})
            return data["data"][0]["embedding"]
        except Exception:
            log.exception("Ошибка эмбеддинга OpenAI-совместимого сервера")
            self._checked_at = 0.0
            return []
