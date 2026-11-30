"""Вход в личный аккаунт: видно, куда ушёл код, и пустой ввод запрашивает его повторно."""

from __future__ import annotations

import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from amelia.clients.personal import login


class SentCodeTypeApp:
    pass


class SentCodeTypeSms:
    pass


class PhoneCodeInvalidError(Exception):
    pass


class SessionPasswordNeededError(Exception):
    pass


def errors_module():
    names = ["FloodWaitError", "PhoneNumberInvalidError", "PhoneNumberBannedError",
             "ApiIdInvalidError", "PhoneCodeExpiredError"]
    module = SimpleNamespace(**{name: type(name, (Exception,), {}) for name in names})
    module.PhoneCodeInvalidError = PhoneCodeInvalidError
    module.SessionPasswordNeededError = SessionPasswordNeededError
    return module


@pytest.fixture
def client(monkeypatch, tmp_path):
    client = SimpleNamespace(
        connect=AsyncMock(), disconnect=AsyncMock(),
        is_user_authorized=AsyncMock(return_value=False),
        send_code_request=AsyncMock(side_effect=[
            SimpleNamespace(type=SentCodeTypeApp(), next_type=SentCodeTypeSms(), timeout=60),
            SimpleNamespace(type=SentCodeTypeSms(), next_type=None, timeout=None),
        ]),
        sign_in=AsyncMock(),
        get_me=AsyncMock(return_value=SimpleNamespace(id=42)),
    )
    telethon = SimpleNamespace(TelegramClient=Mock(return_value=client), errors=errors_module())
    monkeypatch.setitem(sys.modules, "telethon", telethon)
    config = SimpleNamespace(tg_api_id=1, tg_api_hash="fake", tg_session_path=tmp_path / "userbot")
    return client, config


def test_delivery_names_point_to_telegram_app():
    assert "чат «Telegram»" in login.describe_delivery(SentCodeTypeApp())
    assert login.describe_delivery(SentCodeTypeSms()) == "по SMS"


async def test_empty_code_resends_and_wrong_code_retries(client, capsys):
    client, config = client
    client.sign_in.side_effect = [PhoneCodeInvalidError(), None]
    answers = iter(["+7 999 123 45 67", "", "11111", "22222"])

    await login.login(config, ask=lambda _: next(answers), ask_secret=lambda _: "")

    out = capsys.readouterr().out
    assert "чат «Telegram»" in out and "по SMS" in out and "id=42" in out
    assert client.send_code_request.await_count == 2
    assert client.sign_in.await_args.args == ("+7 999 123 45 67", "22222")
    client.disconnect.assert_awaited_once()


async def test_two_step_password(client):
    client, config = client
    client.sign_in.side_effect = [SessionPasswordNeededError(), None]
    answers = iter(["+79991234567", "12345"])

    await login.login(config, ask=lambda _: next(answers), ask_secret=lambda _: "секрет")

    assert client.sign_in.await_args.kwargs == {"password": "секрет"}
