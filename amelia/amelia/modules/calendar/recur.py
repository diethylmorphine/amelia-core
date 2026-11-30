"""Ближайшее вхождение повторяющегося события (RRULE, RFC 5545).

Разворачиваем то, что Google, Outlook и Яндекс пишут для личных событий:
FREQ=DAILY/WEEKLY/MONTHLY/YEARLY с INTERVAL, COUNT, UNTIL, BYDAY без номера
(«по вторникам и четвергам»), BYMONTHDAY и BYMONTH одним числом. Правила вроде
«второй вторник месяца» (BYSETPOS, 2TU) — Unsupported: вызывающий оставит
первое вхождение как есть.

Время повторяется по стенным часам пояса события, поэтому планёрка в 10:00
остаётся в 10:00 и после перехода на зимнее время.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from datetime import date, datetime, time, timedelta, timezone, tzinfo

WEEKDAYS = ("MO", "TU", "WE", "TH", "FR", "SA", "SU")
FREQS = ("DAILY", "WEEKLY", "MONTHLY", "YEARLY")
KNOWN_PARTS = {"FREQ", "INTERVAL", "COUNT", "UNTIL", "BYDAY", "BYMONTHDAY", "BYMONTH", "WKST"}
PERIOD_DAYS = {"DAILY": 1, "WEEKLY": 7}
MAX_STEPS = 5000


class Unsupported(ValueError):
    """Правило есть, но разворачивать его мы не умеем."""


def next_occurrence(start: datetime, rule: str, zone: tzinfo, after: datetime,
                    duration: timedelta, skip: frozenset[datetime] = frozenset()) -> datetime | None:
    """Начало (UTC) первого вхождения, которое к `after` ещё не закончилось.

    `skip` — начала (UTC), убранные EXDATE или перенесённые отдельным VEVENT.
    None — серия закончилась целиком.
    """
    parts = _parse(rule)
    count = _positive(parts["COUNT"]) if "COUNT" in parts else None
    until = _until(parts["UNTIL"], zone) if "UNTIL" in parts else None
    local = start.astimezone(zone)
    first_period = 0
    if count is None and parts["FREQ"] in PERIOD_DAYS:
        # Без COUNT нумерация не важна — перепрыгиваем годы прошлых вхождений сразу.
        lag = ((after - duration).astimezone(zone).date() - local.date()).days
        first_period = max(0, lag // (PERIOD_DAYS[parts["FREQ"]] * _interval(parts)) - 1)
    produced = 0
    for step, moment in enumerate(_series(local, parts, first_period)):
        if step >= MAX_STEPS:
            raise Unsupported("слишком длинная серия")
        utc = moment.astimezone(timezone.utc)
        if (until is not None and utc > until) or (count is not None and produced >= count):
            return None
        produced += 1
        if utc not in skip and utc + duration > after:
            return utc
    return None


def _parse(rule: str) -> dict[str, str]:
    parts: dict[str, str] = {}
    for chunk in rule.split(";"):
        key, _, value = chunk.partition("=")
        if key.strip():
            parts[key.strip().upper()] = value.strip().upper()
    if parts.get("FREQ") not in FREQS:
        raise Unsupported(f"FREQ={parts.get('FREQ')}")
    unknown = set(parts) - KNOWN_PARTS
    if unknown:
        raise Unsupported(", ".join(sorted(unknown)))
    if parts.get("WKST", "MO") != "MO" and parts["FREQ"] == "WEEKLY" and _interval(parts) > 1:
        raise Unsupported("WKST")
    return parts


def _positive(value: str) -> int:
    if not value.isdigit() or int(value) < 1:
        raise Unsupported(value)
    return int(value)


def _interval(parts: dict[str, str]) -> int:
    return _positive(parts.get("INTERVAL", "1"))


def _single(parts: dict[str, str], key: str, low: int, high: int) -> int | None:
    if key not in parts:
        return None
    value = parts[key]
    if not value.isdigit() or not low <= int(value) <= high:
        raise Unsupported(f"{key}={value}")
    return int(value)


def _weekdays(parts: dict[str, str]) -> list[int] | None:
    if "BYDAY" not in parts:
        return None
    days = [token.strip() for token in parts["BYDAY"].split(",")]
    if not days or any(token not in WEEKDAYS for token in days):
        raise Unsupported(f"BYDAY={parts['BYDAY']}")       # «2TU», «-1FR» — не наш случай
    return sorted({WEEKDAYS.index(token) for token in days})


def _until(value: str, zone: tzinfo) -> datetime:
    try:
        if re.fullmatch(r"\d{8}", value):
            day = date(int(value[:4]), int(value[4:6]), int(value[6:8]))
            return datetime.combine(day + timedelta(days=1), time(0), zone).astimezone(timezone.utc) \
                - timedelta(microseconds=1)
        moment = datetime.strptime(value[:15], "%Y%m%dT%H%M%S")
    except ValueError as exc:
        raise Unsupported(f"UNTIL={value}") from exc
    moment = moment.replace(tzinfo=timezone.utc if value.endswith("Z") else zone)
    return moment.astimezone(timezone.utc)


def _series(local: datetime, parts: dict[str, str], first_period: int) -> Iterator[datetime]:
    """Вхождения по порядку, начиная с DTSTART (или с перепрыгнутого периода)."""
    freq, interval = parts["FREQ"], _interval(parts)
    weekdays = _weekdays(parts)
    month_day = _single(parts, "BYMONTHDAY", 1, 31)
    month = _single(parts, "BYMONTH", 1, 12)
    clock = local.timetz().replace(tzinfo=None)

    def at(day: date) -> datetime:
        return datetime.combine(day, clock, local.tzinfo)

    period = first_period
    while True:
        if freq == "DAILY":
            days = [local.date() + timedelta(days=period * interval)]
        elif freq == "WEEKLY":
            monday = local.date() - timedelta(days=local.weekday()) + timedelta(weeks=period * interval)
            days = [monday + timedelta(days=wd) for wd in (weekdays or [local.weekday()])]
        elif freq == "MONTHLY":
            if weekdays is not None:
                raise Unsupported("BYDAY в месячном правиле")
            index = local.month - 1 + period * interval
            days = _valid(local.year + index // 12, index % 12 + 1, month_day or local.day)
        else:
            if weekdays is not None:
                raise Unsupported("BYDAY в годовом правиле")
            days = _valid(local.year + period * interval, month or local.month, month_day or local.day)
        for day in days:
            if day < local.date():
                continue
            if freq == "DAILY" and weekdays is not None and day.weekday() not in weekdays:
                continue
            if freq in ("DAILY", "WEEKLY") and month is not None and day.month != month:
                continue
            yield at(day)
        period += 1
        if period - first_period > MAX_STEPS:
            raise Unsupported("правило не даёт вхождений")     # «30 февраля каждый год»


def _valid(year: int, month: int, day: int) -> list[date]:
    """31-е в апреле и 29 февраля не в високосный — не вхождение (RFC 5545, 3.3.10)."""
    try:
        return [date(year, month, day)]
    except ValueError:
        return []
