"""iCalendar (RFC 5545) на stdlib: выгрузка событий и разбор чужих .ics.

Формат понимают Google Календарь, Outlook, Apple и Яндекс, поэтому
это и есть интеграция без ключей, OAuth и зависимостей. Разбираем только то,
что нужно для событий: VEVENT с UID, SUMMARY, DTSTART/DTEND/DURATION, LOCATION.
У повторяющегося события (RRULE) берём ближайшее вхождение, которое ещё не
закончилось: EXDATE и перенесённые отдельно вхождения (RECURRENCE-ID) пропускаем,
а перенесённое хранится своим событием. Повторный импорт сдвигает серию дальше.
"""

from __future__ import annotations

import logging
import re
from datetime import date, datetime, time, timedelta, timezone, tzinfo
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import recur
from .dates import DEFAULT_MINUTES, EventDraft

log = logging.getLogger(__name__)

PRODID = "-//Amelia//Amelia Core//RU"
MAX_EVENTS = 5000
LINE_OCTETS = 75
RE_DURATION = re.compile(
    r"^([+-])?P(?:(\d+)W)?(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?$", re.I)


# --- выгрузка --------------------------------------------------------------

def _escape(text: str) -> str:
    return (text.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,")
            .replace("\r\n", "\\n").replace("\n", "\\n"))


def _fold(line: str) -> list[str]:
    """Строки длиннее 75 октетов переносятся с пробелом в начале продолжения."""
    out, current = [], ""
    for char in line:
        limit = LINE_OCTETS if not out else LINE_OCTETS - 1
        if len((current + char).encode("utf-8")) > limit:
            out.append(current)
            current = char
        else:
            current += char
    out.append(current)
    return [out[0], *(" " + part for part in out[1:])]


def _utc(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def dump(events, tz: tzinfo, now: datetime | None = None) -> str:
    """events — объекты с uid, title, start, end, all_day, location (UTC)."""
    stamp = _utc(now or datetime.now(timezone.utc))
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", f"PRODID:{PRODID}", "CALSCALE:GREGORIAN",
             "METHOD:PUBLISH", "X-WR-CALNAME:Амелия"]
    for event in events:
        lines += ["BEGIN:VEVENT", f"UID:{event.uid}", f"DTSTAMP:{stamp}"]
        if event.all_day:
            first = event.start.astimezone(tz).date()
            last = event.end.astimezone(tz).date()
            lines += [f"DTSTART;VALUE=DATE:{first:%Y%m%d}",
                      f"DTEND;VALUE=DATE:{max(last, first + timedelta(days=1)):%Y%m%d}"]
        else:
            lines += [f"DTSTART:{_utc(event.start)}", f"DTEND:{_utc(event.end)}"]
        lines.append(f"SUMMARY:{_escape(event.title)}")
        if event.location:
            lines.append(f"LOCATION:{_escape(event.location)}")
        lines.append("END:VEVENT")
    lines.append("END:VCALENDAR")
    return "\r\n".join(part for line in lines for part in _fold(line)) + "\r\n"


# --- разбор ----------------------------------------------------------------

def _unfold(text: str) -> list[str]:
    lines: list[str] = []
    for raw in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if raw[:1] in (" ", "\t") and lines:
            lines[-1] += raw[1:]
        elif raw:
            lines.append(raw)
    return lines


def _unescape(value: str) -> str:
    return re.sub(r"\\([\\;,nN])", lambda m: "\n" if m.group(1) in "nN" else m.group(1), value)


def _split(line: str) -> tuple[str, dict[str, str], str]:
    """«DTSTART;TZID=Europe/Moscow:20261201T150000» → имя, параметры, значение."""
    head, _, value = line.partition(":")
    name, *params = head.split(";")
    options = {}
    for param in params:
        key, _, raw = param.partition("=")
        options[key.upper()] = raw.strip('"')
    return name.upper(), options, value.strip()


def _moment(value: str, params: dict[str, str], tz: tzinfo) -> tuple[datetime, bool] | None:
    """(момент в UTC, весь день?) или None для мусора."""
    try:
        if params.get("VALUE", "").upper() == "DATE" or re.fullmatch(r"\d{8}", value):
            day = date(int(value[:4]), int(value[4:6]), int(value[6:8]))
            return datetime.combine(day, time(0), tz).astimezone(timezone.utc), True
        moment = datetime.strptime(value[:15], "%Y%m%dT%H%M%S")
    except ValueError:
        return None
    return moment.replace(tzinfo=_zone(value, params, tz)).astimezone(timezone.utc), False


def _zone(value: str, params: dict[str, str], tz: tzinfo) -> tzinfo:
    """Пояс, по стенным часам которого записано время (и повторяется серия)."""
    if value.upper().endswith("Z"):
        return timezone.utc
    if params.get("TZID"):
        try:
            return ZoneInfo(params["TZID"])
        except (ZoneInfoNotFoundError, ValueError):
            pass                    # Outlook пишет «Russian Standard Time» — берём свой пояс
    return tz


def _moments(prop: tuple[dict, str] | None, tz: tzinfo) -> set[datetime]:
    """EXDATE может перечислять несколько дат через запятую."""
    if prop is None:
        return set()
    params, values = prop
    found = (_moment(value.strip(), params, tz) for value in values.split(","))
    return {moment for moment, _ in filter(None, found)}


def _duration(value: str) -> timedelta | None:
    match = RE_DURATION.match(value.strip())
    if not match:
        return None
    sign, weeks, days, hours, minutes, seconds = match.groups()
    delta = timedelta(weeks=int(weeks or 0), days=int(days or 0), hours=int(hours or 0),
                      minutes=int(minutes or 0), seconds=int(seconds or 0))
    return -delta if sign == "-" else delta


Props = dict[str, tuple[dict, str]]


def _uid(props: Props) -> str | None:
    return props.get("UID", ({}, ""))[1].strip()[:200] or None


def _override(props: Props, tz: tzinfo) -> datetime | None:
    """Начало вхождения серии, которое этот VEVENT переносит или отменяет."""
    if "RECURRENCE-ID" not in props:
        return None
    found = _moment(props["RECURRENCE-ID"][1], props["RECURRENCE-ID"][0], tz)
    return found[0] if found else None


def _event(props: Props, tz: tzinfo, now: datetime, moved: set[datetime]) -> EventDraft | None:
    if "DTSTART" not in props:
        return None
    if props.get("STATUS", ({}, ""))[1].upper() == "CANCELLED":
        return None
    parsed = _moment(props["DTSTART"][1], props["DTSTART"][0], tz)
    if parsed is None:
        return None
    start, all_day = parsed
    end = None
    if "DTEND" in props:
        found = _moment(props["DTEND"][1], props["DTEND"][0], tz)
        end = found[0] if found else None
    elif "DURATION" in props:
        delta = _duration(props["DURATION"][1])
        end = start + delta if delta else None
    if end is None or end <= start:
        end = start + (timedelta(days=1) if all_day else timedelta(minutes=DEFAULT_MINUTES))
    uid, original = _uid(props), _override(props, tz)
    if uid and original is not None:
        uid = f"{uid}#{_utc(original)}"          # перенесённое вхождение — отдельное событие
    recurring = "RRULE" in props and original is None
    if recurring:
        zone = tz if all_day else _zone(props["DTSTART"][1], props["DTSTART"][0], tz)
        skip = frozenset(moved | _moments(props.get("EXDATE"), tz))
        try:
            upcoming = recur.next_occurrence(start, props["RRULE"][1], zone, now, end - start, skip)
        except recur.Unsupported as exc:
            log.info("Повторение «%s» не развернуть (%s) — оставляю первое вхождение", uid, exc)
        else:
            if upcoming is not None:
                start, end = upcoming, upcoming + (end - start)
    title = _unescape(props.get("SUMMARY", ({}, ""))[1]).strip() or "Событие"
    return EventDraft(
        title=title[:200], start=start, end=end, all_day=all_day,
        location=_unescape(props.get("LOCATION", ({}, ""))[1]).strip()[:200],
        uid=uid, recurring=recurring,
    )


def _components(text: str) -> list[Props]:
    """Свойства каждого VEVENT верхнего уровня; VALARM и прочее внутри — не наше."""
    found: list[Props] = []
    props: Props | None = None
    depth = 0
    for line in _unfold(text):
        name, params, value = _split(line)
        if name == "BEGIN":
            if value.upper() == "VEVENT" and props is None:
                props, depth = {}, 0
            elif props is not None:
                depth += 1
            continue
        if name == "END":
            if props is not None and depth:
                depth -= 1
            elif props is not None and value.upper() == "VEVENT":
                found.append(props)
                props = None
                if len(found) >= MAX_EVENTS:
                    log.warning("В календаре больше %d событий — остальные пропущены", MAX_EVENTS)
                    break
            continue
        if props is None or depth:
            continue
        if name == "EXDATE" and name in props:              # EXDATE бывает строкой на каждую дату
            props[name] = (props[name][0], f"{props[name][1]},{value}")
        elif name not in props:
            props[name] = (params, value)
    return found


def load(text: str, tz: tzinfo, now: datetime | None = None) -> list[EventDraft]:
    """Все события из .ics. Битые VEVENT пропускаются, остальные читаются."""
    now = now or datetime.now(timezone.utc)
    components = _components(text)
    moved: dict[str, set[datetime]] = {}
    for props in components:
        original = _override(props, tz)
        if original is not None and _uid(props):
            moved.setdefault(_uid(props), set()).add(original)
    events = (_event(props, tz, now, moved.get(_uid(props) or "", set())) for props in components)
    return [event for event in events if event is not None]
