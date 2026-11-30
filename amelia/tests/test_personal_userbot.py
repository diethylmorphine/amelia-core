from __future__ import annotations

import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import pytest

from amelia.clients.personal import userbot


class FloodWaitError(Exception):
    def __init__(self, seconds: int) -> None:
        self.seconds = seconds


@pytest.fixture
def mtproto(monkeypatch, tmp_path):
    client = SimpleNamespace(
        connect=AsyncMock(),
        disconnect=AsyncMock(),
        is_user_authorized=AsyncMock(return_value=True),
        on=Mock(return_value=lambda handler: handler),
        send_message=AsyncMock(),
    )
    telethon = SimpleNamespace(
        TelegramClient=Mock(return_value=client),
        events=SimpleNamespace(NewMessage=Mock()),
    )
    monkeypatch.setitem(sys.modules, "telethon", telethon)
    monkeypatch.setitem(sys.modules, "telethon.errors", SimpleNamespace(FloodWaitError=FloodWaitError))
    config = SimpleNamespace(tg_api_id=1, tg_api_hash="fake", tg_session_path=tmp_path / "userbot")
    return userbot.TelethonUserbot(config), client, telethon


async def test_start_configures_telethon_reconnect(mtproto):
    transport, client, telethon = mtproto
    await transport.start(AsyncMock())
    try:
        options = telethon.TelegramClient.call_args.kwargs
        assert options == {
            "auto_reconnect": True,
            "connection_retries": userbot.RECONNECT_ATTEMPTS,
            "retry_delay": userbot.RECONNECT_DELAY,
            "flood_sleep_threshold": 0,
        }
        client.connect.assert_awaited_once()
        client.on.assert_called_once()
    finally:
        await transport.stop()
    client.disconnect.assert_awaited_once()


@pytest.mark.parametrize("seconds", [17, userbot.MAX_FLOOD_WAIT])
async def test_send_waits_and_retries_once(mtproto, monkeypatch, seconds):
    transport, client, _ = mtproto
    sleep = AsyncMock()
    monkeypatch.setattr(userbot, "asyncio", SimpleNamespace(sleep=sleep))
    client.send_message.side_effect = [FloodWaitError(seconds), None]
    await transport.start(AsyncMock())
    await transport.send("42", "Привет")
    sleep.assert_awaited_once_with(seconds)
    assert client.send_message.await_args_list == [call(42, "Привет"), call(42, "Привет")]


@pytest.mark.parametrize(
    ("waits", "attempts"),
    [([userbot.MAX_FLOOD_WAIT + 1], 1), ([17, 20], 2)],
)
async def test_send_propagates_flood_wait_after_budget(mtproto, monkeypatch, waits, attempts):
    transport, client, _ = mtproto
    sleep = AsyncMock()
    monkeypatch.setattr(userbot, "asyncio", SimpleNamespace(sleep=sleep))
    client.send_message.side_effect = [FloodWaitError(seconds) for seconds in waits]
    await transport.start(AsyncMock())
    with pytest.raises(FloodWaitError) as error:
        await transport.send("42", "Привет")
    assert error.value.seconds == waits[-1]
    assert client.send_message.await_count == attempts
    assert sleep.await_args_list == ([call(waits[0])] if attempts == 2 else [])


@pytest.mark.parametrize(
    ("options", "reverse", "expected_ids"),
    [({}, False, [8, 9]), ({"oldest_first": True}, True, [7, 8])],
)
async def test_history_selects_requested_window_in_chronological_order(
    mtproto, options, reverse, expected_ids,
):
    transport, client, _ = mtproto
    entity = object()
    client.get_entity = AsyncMock(return_value=entity)

    scanned = []

    async def iter_messages(entity, *, min_id, reverse):
        ids = [message_id for message_id in range(1, 11) if message_id > min_id]
        if not reverse:
            ids.reverse()
        for message_id in ids:
            scanned.append(message_id)
            caption = "Текст" if message_id in {7, 8, 9} else None
            yield SimpleNamespace(id=message_id, chat_id=42, message=caption)

    client.iter_messages = Mock(side_effect=iter_messages)
    await transport.start(AsyncMock())
    messages = await transport.history("@contact", after_id=3, limit=2, **options)

    assert [message.message_id for message in messages] == expected_ids
    assert scanned == ([4, 5, 6, 7, 8] if reverse else [10, 9, 8])
    client.get_entity.assert_awaited_once_with("contact")
    client.iter_messages.assert_called_once_with(entity, min_id=3, reverse=reverse)


async def test_history_retries_without_duplicating_messages(mtproto, monkeypatch):
    transport, client, _ = mtproto
    client.get_entity = AsyncMock(return_value=object())
    sleep = AsyncMock()
    monkeypatch.setattr(userbot, "asyncio", SimpleNamespace(sleep=sleep))
    attempts = 0

    async def iter_messages(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        yield SimpleNamespace(id=4, chat_id=42, message="первое")
        if attempts == 1:
            raise FloodWaitError(17)
        yield SimpleNamespace(id=5, chat_id=42, message="второе")

    client.iter_messages = iter_messages
    await transport.start(AsyncMock())
    messages = await transport.history("42", after_id=3, limit=2, oldest_first=True)
    assert [message.message_id for message in messages] == [4, 5]
    sleep.assert_awaited_once_with(17)


async def test_resolve_does_not_retry_long_flood_wait(mtproto, monkeypatch):
    transport, client, _ = mtproto
    client.get_entity = AsyncMock(side_effect=FloodWaitError(userbot.MAX_FLOOD_WAIT + 1))
    sleep = AsyncMock()
    monkeypatch.setattr(userbot, "asyncio", SimpleNamespace(sleep=sleep))
    await transport.start(AsyncMock())
    with pytest.raises(FloodWaitError):
        await transport.resolve_chat_id("@contact")
    client.get_entity.assert_awaited_once_with("contact")
    sleep.assert_not_awaited()
