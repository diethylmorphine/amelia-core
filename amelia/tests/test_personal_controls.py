import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from amelia.clients.personal.models import Incoming
from amelia.clients.personal.responder import AutoResponder
from amelia.clients.personal.suite import PersonalSuite
from amelia.config import Config
from amelia.core.logic.intents import Intent


def responder_fixture():
    kernel = SimpleNamespace(
        config=Config(tg_autoreply_enabled=True, tg_debounce=0, tg_max_replies_per_hour=1),
        llm=SimpleNamespace(available=AsyncMock(return_value=True), complete=AsyncMock()),
        sessions=SimpleNamespace(as_prompt_block=AsyncMock(return_value=""), append=AsyncMock()),
        memory=SimpleNamespace(recall=AsyncMock(return_value=[])),
    )
    transport = SimpleNamespace(send=AsyncMock(), typing=AsyncMock())
    return AutoResponder(kernel, transport, AsyncMock())


async def test_concurrent_replies_obey_hourly_limit():
    responder = responder_fixture()
    both_generating = asyncio.Event()
    started = 0

    async def complete(*args, **kwargs):
        nonlocal started
        started += 1
        if started == 2:
            both_generating.set()
        await both_generating.wait()
        return "I'll let the owner know."

    responder.kernel.llm.complete.side_effect = complete
    await asyncio.wait_for(asyncio.gather(
        responder._flush("1", [Incoming("1", "1", "Hello")]),
        responder._flush("2", [Incoming("2", "2", "Hello")]),
    ), timeout=2)
    responder.transport.send.assert_awaited_once()


async def test_shutdown_cancels_an_in_flight_reply():
    responder = responder_fixture()
    generating = asyncio.Event()
    cancelled = asyncio.Event()

    async def complete(*args, **kwargs):
        generating.set()
        try:
            await asyncio.Future()
        finally:
            cancelled.set()

    responder.kernel.llm.complete.side_effect = complete
    responder.debouncer.push(Incoming("1", "1", "Hello"))
    await asyncio.wait_for(generating.wait(), timeout=2)
    await responder.close()
    assert cancelled.is_set()
    responder.transport.send.assert_not_awaited()


@pytest.mark.parametrize(("command", "intent"), [("actions", Intent.ACTIONS), ("undo", Intent.UNDO)])
async def test_action_commands_only_dispatch_from_owner_dm(command, intent):
    actions = SimpleNamespace(handle=AsyncMock(return_value=SimpleNamespace(text="Done")))
    kernel = SimpleNamespace(config=Config(owner_id="42"), modules=Mock())
    kernel.modules.by_name.return_value = actions
    suite = PersonalSuite(kernel, AsyncMock())

    await suite.handle_command(43, f"/tg {command}", chat_id=43)
    await suite.handle_command(42, f"/tg {command}", chat_id=-100)
    actions.handle.assert_not_awaited()

    response = await suite.handle_command(42, f"/tg {command}", quoted="forge", chat_id=42)
    assert response == "Done"
    request, dispatched_intent = actions.handle.await_args.args
    assert (request.user_id, request.text, dispatched_intent) == ("42", "", intent)
