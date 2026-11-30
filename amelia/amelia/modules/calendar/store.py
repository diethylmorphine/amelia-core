"""События календаря в общей SQLite ядра (таблица calendar_events)."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timezone

from .dates import EventDraft


@dataclass(frozen=True)
class Event:
    id: int
    uid: str
    user_id: str
    title: str
    start: datetime
    end: datetime
    all_day: bool
    location: str
    origin: str          # local | import | sync
    source: str          # клиент, куда доставлять напоминание
    chat_id: str | None
    job_id: int | None


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds")


def new_uid() -> str:
    return f"{uuid.uuid4()}@amelia"


def _schedule_fields(event: Event) -> tuple:
    """Всё, от чего зависят время и получатель напоминания."""
    return event.title, event.start, event.end, event.all_day, event.source, event.chat_id


class CalendarStore:
    def __init__(self, kernel) -> None:
        self.kernel = kernel

    @property
    def db(self):
        return self.kernel.memory.db

    @staticmethod
    def _event(row) -> Event:
        return Event(
            id=row["id"], uid=row["uid"], user_id=row["user_id"], title=row["title"],
            start=datetime.fromisoformat(row["starts_at"]), end=datetime.fromisoformat(row["ends_at"]),
            all_day=bool(row["all_day"]), location=row["location"], origin=row["origin"],
            source=row["source"], chat_id=row["chat_id"], job_id=row["job_id"],
        )

    def get(self, event_id: int, user_id: str | None = None) -> Event | None:
        sql, params = "SELECT * FROM calendar_events WHERE id = ?", [event_id]
        if user_id:
            sql += " AND user_id = ?"
            params.append(user_id)
        row = self.db.execute(sql, params).fetchone()
        return self._event(row) if row else None

    def by_uid(self, uid: str, user_id: str | None = None) -> Event | None:
        """С `user_id` — только событие этого пользователя (с учётом `_key`)."""
        key = self._key(uid, user_id) if user_id else uid
        row = self.db.execute("SELECT * FROM calendar_events WHERE uid = ?", (key,)).fetchone()
        return self._event(row) if row else None

    def _key(self, uid: str, user_id: str) -> str:
        """UID в таблице глобально уникален, а файлы .ics у пользователей разные.

        Если такой UID уже занят чужим событием, храним свой под «user_id:uid»,
        чтобы импорт одного пользователя не переписал событие и напоминание другого.
        """
        row = self.db.execute("SELECT user_id FROM calendar_events WHERE uid = ?", (uid,)).fetchone()
        return uid if row is None or row["user_id"] == user_id else f"{user_id}:{uid}"

    def save(self, draft: EventDraft, *, user_id: str, origin: str, source: str,
             chat_id: str | None) -> tuple[Event, bool]:
        """Новое или обновлённое по uid событие и флаг «надо переставить напоминание».

        Напоминание переставляется, если поменялось время или название либо
        получатель (`source`/`chat_id`): иначе оно ушло бы в старый чат.
        """
        uid = self._key(draft.uid or new_uid(), user_id)
        old = self.by_uid(uid)
        values = (draft.title, _iso(draft.start), _iso(draft.end), int(draft.all_day),
                  draft.location, source, chat_id)
        with self.db:
            if old is None:
                self.db.execute(
                    "INSERT INTO calendar_events (uid, user_id, title, starts_at, ends_at, all_day,"
                    " location, source, chat_id, origin, created_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (uid, user_id, *values, origin, _iso(datetime.now(timezone.utc))),
                )
            else:
                self.db.execute(
                    "UPDATE calendar_events SET title = ?, starts_at = ?, ends_at = ?, all_day = ?,"
                    " location = ?, source = ?, chat_id = ? WHERE uid = ?",
                    (*values, uid),
                )
        event = self.by_uid(uid)
        changed = old is None or _schedule_fields(old) != _schedule_fields(event)
        return event, changed

    def set_job(self, event_id: int, job_id: int | None) -> None:
        with self.db:
            self.db.execute("UPDATE calendar_events SET job_id = ? WHERE id = ?", (job_id, event_id))

    def delete(self, event_id: int) -> None:
        with self.db:
            self.db.execute("DELETE FROM calendar_events WHERE id = ?", (event_id,))

    def between(self, user_id: str, start: datetime, end: datetime) -> list[Event]:
        """События, которые пересекаются с [start, end)."""
        rows = self.db.execute(
            "SELECT * FROM calendar_events WHERE user_id = ? AND starts_at < ? AND ends_at > ?"
            " ORDER BY starts_at, id",
            (user_id, _iso(end), _iso(start)),
        )
        return [self._event(row) for row in rows]

    def upcoming(self, user_id: str, limit: int) -> list[Event]:
        rows = self.db.execute(
            "SELECT * FROM calendar_events WHERE user_id = ? AND ends_at > ? ORDER BY starts_at, id LIMIT ?",
            (user_id, _iso(datetime.now(timezone.utc)), limit),
        )
        return [self._event(row) for row in rows]

    def everything(self) -> list[Event]:
        return [self._event(row) for row in
                self.db.execute("SELECT * FROM calendar_events ORDER BY starts_at, id")]
