"""Запуск подписок iCalendar и обмена CalDAV по планировщику."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from urllib.parse import urljoin, urlsplit

from . import ics
from .dates import EventDraft
from .module import FETCH_TIMEOUT, read_source
from .store import Event

log = logging.getLogger(__name__)
SYNC_KIND = "calendar_sync"
SYNC_FIELDS = ("SUMMARY", "DTSTART", "DTEND", "LOCATION")


def fingerprint(item: Event | EventDraft) -> str:
    def stamp(value: datetime) -> str:
        return value.astimezone(timezone.utc).isoformat(timespec="seconds")

    return json.dumps((item.title, stamp(item.start), stamp(item.end), item.all_day, item.location))


def source_key(kind: str, url: str) -> str:
    return f"{kind}:{hashlib.sha256(url.encode()).hexdigest()}"


@dataclass(frozen=True)
class RemoteEvent:
    url: str
    draft: EventDraft


class CalDAVBackend:
    def __init__(self, config) -> None:
        self.config = config
        self.url = config.calendar_caldav_url

    def _client(self):
        from caldav import DAVClient

        parts = urlsplit(self.url)
        if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username:
            raise ValueError("Нужен HTTP(S)-адрес коллекции CalDAV без учётных данных")
        return DAVClient(
            url=self.url, username=self.config.calendar_caldav_username or None,
            password=self.config.calendar_caldav_password or None, timeout=FETCH_TIMEOUT,
        )

    def events(self) -> list[RemoteEvent]:
        with self._client() as client:
            found = []
            for event in client.calendar(url=self.url).events():
                drafts = ics.load(event.data, self.config.tz)
                if len(drafts) == 1 and drafts[0].uid and not drafts[0].recurring:
                    found.append(RemoteEvent(str(event.url), drafts[0]))
            return found

    def create(self, event: Event) -> None:
        with self._client() as client:
            client.calendar(url=self.url).save_event(
                ics.dump([event], self.config.tz), no_overwrite=True,
            )

    def update(self, previous: RemoteEvent, event: Event) -> bool:
        from icalendar import Calendar

        url = urljoin(self.url, previous.url)
        base, target = urlsplit(self.url), urlsplit(url)
        if (target.scheme, target.netloc) != (base.scheme, base.netloc):
            raise ValueError("Ресурс события расположен на другом CalDAV-сервере")
        with self._client() as client:
            response = client.request(url)
            etag = response.headers.get("ETag")
            if response.status != 200 or not etag or etag.startswith("W/"):
                return False
            raw = response.raw
            snapshot = ics.load(raw.decode("utf-8") if isinstance(raw, bytes) else raw, self.config.tz)
            if (len(snapshot) != 1 or snapshot[0].recurring or snapshot[0].uid != event.uid
                    or fingerprint(snapshot[0]) != fingerprint(previous.draft)):
                return False
            document = Calendar.from_ical(raw)
            component, = document.walk("VEVENT")
            replacement, = Calendar.from_ical(ics.dump([event], self.config.tz)).walk("VEVENT")
            for key in (*SYNC_FIELDS, "DURATION"):
                component.pop(key, None)
                if key in replacement:
                    component[key] = replacement[key]
            component["DTSTAMP"] = replacement["DTSTAMP"]
            component.add("SEQUENCE", int(component.pop("SEQUENCE", 0)) + 1)
            updated = client.request(url, method="PUT", body=document.to_ical(),
                                     headers={"If-Match": etag, "Content-Type": "text/calendar"})
            return updated.status in {200, 201, 204}


class CalendarSync:
    def __init__(self, module) -> None:
        self.module = module
        self.kernel = module.kernel
        self.config = self.kernel.config
        self.user_id = self.config.calendar_sync_user or self.config.owner_id or "local"
        self._task: asyncio.Task | None = None
        self._active = False
        self._lock = asyncio.Lock()

    async def start(self) -> None:
        if not self.config.scheduler_enabled:
            return
        self._active = True
        self.kernel.bus.on("job.fired", self.on_job)
        every = self.config.calendar_sync_interval
        job = await self.kernel.scheduler.ensure_recurring(
            "синхронизация календаря", datetime.now(timezone.utc) + timedelta(seconds=30),
            kind=SYNC_KIND, every=every, user_id=self.user_id,
        )
        if job is None:
            await self.kernel.scheduler.update_recurring_interval(kind=SYNC_KIND, every=every)

    async def stop(self) -> None:
        self._active = False
        if self._task is not None and not self._task.done():
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)

    async def on_job(self, job) -> None:
        if self._active and job.kind == SYNC_KIND and (self._task is None or self._task.done()):
            self._task = asyncio.create_task(self.run_once())

    async def run_once(self) -> None:
        async with self._lock:
            for url in self.config.calendar_ical_urls:
                try:
                    await self._pull_feed(url)
                except Exception as exc:
                    log.warning("Не удалось обновить подписку iCalendar (%s)", type(exc).__name__)
            if self.config.calendar_caldav_url:
                try:
                    await self._reconcile(CalDAVBackend(self.config))
                except ImportError:
                    log.warning('Для CalDAV установите дополнение pip install -e ".[calendar]"')
                except Exception as exc:
                    log.warning("Не удалось синхронизировать CalDAV (%s)", type(exc).__name__)

    async def _pull_feed(self, url: str) -> None:
        if urlsplit(url).scheme.lower() not in {"http", "https", "webcal"}:
            raise ValueError("Подписка должна быть HTTP(S) или webcal")
        origin = source_key("ical", url)
        text = await asyncio.to_thread(read_source, url)
        for draft in ics.load(text, self.config.tz):
            if not draft.uid:
                continue
            existing = self.module.store.by_uid(draft.uid)
            if existing and (existing.user_id != self.user_id or existing.origin != origin):
                continue
            if existing is None or fingerprint(existing) != fingerprint(draft):
                await self._save(draft, origin, existing)

    async def _save(self, draft: EventDraft, origin: str, existing: Event | None) -> None:
        use_bot = self.user_id == self.config.owner_id and bool(self.config.bot_token)
        source = existing.source if existing is not None else "telegram" if use_bot else "cli"
        chat = existing.chat_id if existing is not None else self.user_id if use_bot else None
        await self.module.add_event(draft, user_id=self.user_id, source=source, chat_id=chat, origin=origin)

    async def _reconcile(self, backend: CalDAVBackend) -> None:
        origin = source_key("caldav", backend.url)
        common = self._common_versions(origin)
        remote_events = await asyncio.to_thread(backend.events)
        known = {remote.draft.uid for remote in remote_events}
        for remote in remote_events:
            await self._merge_remote(backend, origin, common, remote)
        for event in self.module.store.upcoming(self.user_id, -1):
            if event.origin == "local" and event.uid not in known and event.uid not in common:
                await asyncio.to_thread(backend.create, event)
                self._remember(origin, event.uid, fingerprint(event))

    async def _merge_remote(self, backend, origin: str, common: dict[str, str], remote: RemoteEvent) -> None:
        draft = remote.draft
        uid = draft.uid
        local = self.module.store.by_uid(uid)
        previous = common.get(uid)
        remote_value = fingerprint(draft)
        if local is None:
            if previous is None:
                await self._save(draft, origin, None)
                self._remember(origin, uid, remote_value)
            return
        if local.user_id != self.user_id or local.origin not in ("local", origin):
            return
        local_value = fingerprint(local)
        if local_value == remote_value:
            if previous != remote_value:
                self._remember(origin, uid, remote_value)
        elif previous is None or remote_value != previous:
            # При первом совпавшем UID и при одновременном изменении приоритет у сервера.
            await self._save(draft, origin, local)
            self._remember(origin, uid, remote_value)
        elif await asyncio.to_thread(backend.update, remote, local):
            self._remember(origin, uid, local_value)

    def _common_versions(self, backend: str) -> dict[str, str]:
        db = self.module.store.db
        rows = db.execute(
            "SELECT uid, fingerprint FROM calendar_sync_state WHERE backend = ? AND user_id = ?",
            (backend, self.user_id),
        )
        return {row["uid"]: row["fingerprint"] for row in rows}

    def _remember(self, backend: str, uid: str, value: str) -> None:
        db = self.module.store.db
        with db:
            db.execute(
                "INSERT INTO calendar_sync_state (backend, user_id, uid, fingerprint) VALUES (?, ?, ?, ?)"
                " ON CONFLICT(backend, user_id, uid) DO UPDATE SET fingerprint=excluded.fingerprint",
                (backend, self.user_id, uid, value),
            )
