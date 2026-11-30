from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest
from test_personal_telegram import OWNER, FakeLLM, make_config

from amelia.core.kernel import Kernel
from amelia.modules.calendar import ics, sync
from amelia.modules.calendar.dates import EventDraft
from amelia.modules.calendar.store import Event

FEED = "https://calendar.example/Private-Fake-CaseSensitive.ics"
CALDAV = "https://calendar.example/dav/personal/"


def future(uid: str, title: str) -> EventDraft:
    start = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(days=2)
    return EventDraft(title, start, start + timedelta(hours=1), uid=uid)


async def start_calendar(tmp_path, **overrides):
    config = make_config(tmp_path, calendar_path=tmp_path / "calendar.ics", **overrides)
    kernel = Kernel(config)
    kernel.llm = kernel.memory.llm = FakeLLM()
    await kernel.start()
    return kernel, kernel.modules.by_name("calendar")


async def test_scheduled_feed_updates_by_uid_without_touching_other_users(tmp_path, monkeypatch):
    kernel, calendar = await start_calendar(tmp_path, calendar_ical_urls=(FEED,))
    initial = future("external-uid", "Встреча")
    other = future("other-owner-uid", "Чужое событие")
    await calendar.add_event(other, user_id="other")
    read = Mock(side_effect=[
        ics.dump([initial, replace(other, title="Перезаписать")], kernel.config.tz),
        ics.dump([replace(initial, title="Перенесённая встреча")], kernel.config.tz),
    ])
    monkeypatch.setattr(sync, "read_source", read)
    try:
        job, = await kernel.scheduler.pending(OWNER, include_internal=True)
        assert job.kind == "calendar_sync"
        assert not any(item.kind == "calendar_sync" for item in await kernel.scheduler.pending(OWNER))
        await kernel.bus.emit("job.fired", job)
        await calendar.sync._task
        imported = calendar.store.by_uid(initial.uid)
        assert imported.title == initial.title and imported.user_id == OWNER
        await calendar.sync.run_once()
        updated = calendar.store.by_uid(initial.uid)
        assert updated.id == imported.id and updated.title == "Перенесённая встреча"
        assert calendar.store.by_uid(other.uid).title == other.title
        assert [call.args for call in read.call_args_list] == [(FEED,), (FEED,)]
    finally:
        await kernel.stop()


async def test_caldav_roundtrip_and_conflict_preserve_scopes(tmp_path, monkeypatch):
    kernel, calendar = await start_calendar(
        tmp_path, calendar_caldav_url=CALDAV, scheduler_enabled=False,
    )
    local = future("amelia-event", "Запись Амелии")
    remote = future("external-event", "Запись с сервера")
    other = future("private-other", "Событие другого пользователя")
    await calendar.add_event(local, user_id=OWNER)
    await calendar.add_event(other, user_id="other")
    remote_drafts = {remote.uid: remote}
    created = []
    updated = []

    def push(event, actions):
        actions.append(event.uid)
        remote_drafts[event.uid] = EventDraft(
            event.title, event.start, event.end, event.all_day, event.location, event.uid,
        )
        return True

    backend = SimpleNamespace(
        url=CALDAV,
        events=lambda: [sync.RemoteEvent(f"{CALDAV}{uid}.ics", draft)
                        for uid, draft in remote_drafts.items()],
        create=lambda event: push(event, created),
        update=lambda _previous, event: push(event, updated),
    )
    monkeypatch.setattr(sync, "CalDAVBackend", lambda config: backend)
    try:
        await calendar.sync.run_once()
        assert created == [local.uid]
        assert calendar.store.by_uid(remote.uid).title == remote.title
        await calendar.add_event(replace(local, title="Локальная правка"), user_id=OWNER)
        await calendar.sync.run_once()
        assert updated == [local.uid] and remote_drafts[local.uid].title == "Локальная правка"
        await calendar.add_event(replace(local, title="Локальный конфликт"), user_id=OWNER)
        remote_drafts[local.uid] = replace(local, title="Серверная правка")
        await asyncio.gather(calendar.sync.run_once(), calendar.sync.run_once())
        assert calendar.store.by_uid(local.uid).title == "Серверная правка"
        assert updated == [local.uid]
        assert other.uid not in remote_drafts
    finally:
        await kernel.stop()


async def test_failed_feed_does_not_prevent_next_feed(tmp_path, monkeypatch, caplog):
    second = "https://calendar.example/second.ics"
    kernel, calendar = await start_calendar(
        tmp_path, calendar_ical_urls=(FEED, second), scheduler_enabled=False,
    )
    event = future("works", "Встреча")
    monkeypatch.setattr(sync, "read_source", Mock(side_effect=[
        OSError(FEED), ics.dump([event], kernel.config.tz),
    ]))
    try:
        await calendar.sync.run_once()
        assert calendar.store.by_uid(event.uid) is not None
        assert FEED not in caplog.text
    finally:
        await kernel.stop()


def test_caldav_update_preserves_properties_and_requires_version(monkeypatch, tmp_path):
    icalendar = pytest.importorskip("icalendar")
    config = make_config(tmp_path, calendar_caldav_url=CALDAV)
    previous = future("linked", "Старое название")
    document = icalendar.Calendar.from_ical(ics.dump([previous], config.tz))
    document.walk("VEVENT")[0].add("DESCRIPTION", "Текст на сервере")
    remote = sync.RemoteEvent(f"{CALDAV}linked.ics", previous)
    event = Event(1, previous.uid, OWNER, "Новое название", previous.start, previous.end,
                  False, "", "local", "cli", None, None)
    request = Mock(side_effect=[
        SimpleNamespace(status=200, headers={"ETag": '"revision-1"'}, raw=document.to_ical()),
        SimpleNamespace(status=412),
    ])
    context = MagicMock()
    context.__enter__.return_value.request = request
    backend = sync.CalDAVBackend(config)
    monkeypatch.setattr(backend, "_client", lambda: context)

    assert not backend.update(remote, event)
    args = request.call_args.kwargs
    assert args["method"] == "PUT" and args["headers"]["If-Match"] == '"revision-1"'
    component, = icalendar.Calendar.from_ical(args["body"]).walk("VEVENT")
    assert str(component["SUMMARY"]) == event.title
    assert str(component["DESCRIPTION"]) == "Текст на сервере"


async def test_manual_import_counts_uid_for_requesting_user(tmp_path):
    kernel, calendar = await start_calendar(tmp_path, scheduler_enabled=False)
    draft = future("shared-origin-uid", "Встреча")
    text = ics.dump([draft], kernel.config.tz)
    try:
        await calendar.add_event(draft, user_id="other")
        first = await calendar.import_ics(text, user_id=OWNER, source="cli")
        second = await calendar.import_ics(text, user_id=OWNER, source="cli")
        assert "новых 1, обновлено 0" in first
        assert "новых 0, обновлено 0, без изменений 1" in second
    finally:
        await kernel.stop()
