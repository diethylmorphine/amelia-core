"""Разбор события по-русски: когда, сколько длится, как называется.

Поверх `remind.timeparse` («завтра в 15», «в пятницу в 10», «через 2 часа»)
добавлено то, без чего календарь не календарь: явные даты («25.12», «5 декабря»),
длительность («на 2 часа», «до 18:30») и события на весь день.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone, tzinfo

from ..remind.timeparse import RE_AT, parse

DEFAULT_MINUTES = 60
MAX_MINUTES = 14 * 24 * 60            # событие дольше двух недель — скорее опечатка

MONTHS = {
    "январ": 1, "феврал": 2, "март": 3, "апрел": 4, "ма": 5, "июн": 6,
    "июл": 7, "август": 8, "сентябр": 9, "октябр": 10, "ноябр": 11, "декабр": 12,
}
RE_NUMERIC_DATE = re.compile(r"\b(\d{1,2})[./](\d{1,2})(?:[./](\d{2}|\d{4}))?\b")
RE_WORD_DATE = re.compile(
    r"\b(\d{1,2})\s+(январ[яь]|феврал[яь]|марта?|апрел[яь]|ма[яй]|июн[яь]|июл[яь]|августа?|"
    r"сентябр[яь]|октябр[яь]|ноябр[яь]|декабр[яь])(?:\s+(\d{4}))?(?:\s*года?)?\b", re.I)
RE_TODAY = re.compile(r"\bсегодня\b", re.I)
RE_ALL_DAY = re.compile(r"\b(весь|целый)\s+день\b", re.I)
RE_FOR = re.compile(r"\bна\s+(\d+(?:[.,]5)?)?\s*(час(?:а|ов)?|минут[уы]?|мин)\b", re.I)
RE_UNTIL = re.compile(r"\bдо\s+(\d{1,2})(?:[:.](\d{2}))?\b", re.I)
# «в 7 вечера», «около 7 вечера», «на 8 утра», «в 2 часа дня» — час с частью суток.
RE_DAYPART = re.compile(
    r"\b(?:(?:в|на|около|к|примерно\s+в)\s+)?(\d{1,2})(?:[:.](\d{2}))?\s*(?:час(?:а|ов)?\s+)?"
    r"(утра|дня|вечера|ночи)\b", re.I)
# «около 7», «на 19:30», «к 8» в конце фразы или перед знаком — тоже время, а не «на 2 часа».
RE_LOOSE_AT = re.compile(r"\b(?:около|на|к|примерно\s+в)\s+(\d{1,2})(?:[:.](\d{2}))?(?=\s*(?:$|[,.!?;)]))",
                         re.I)
RE_LEADING_PREPOSITION = re.compile(r"^(?:на|в|к)\s+", re.I)


def _hour24(hour: int, part: str) -> int:
    part = part.lower()
    if part in ("утра", "ночи"):
        return 0 if hour == 12 else hour
    if part == "дня":
        return hour + 12 if hour <= 6 else hour
    return hour + 12 if hour < 12 else hour         # вечера


def _normalize_time(text: str) -> str:
    """Разговорное время → «в ЧЧ:ММ», которое понимает timeparse."""
    def daypart(match: re.Match) -> str:
        hour, minute = int(match.group(1)), int(match.group(2) or 0)
        if hour > 12 or minute > 59:
            return match.group(0)
        return f"в {_hour24(hour, match.group(3))}:{minute:02d}"

    def loose(match: re.Match) -> str:
        hour, minute = int(match.group(1)), int(match.group(2) or 0)
        return f"в {hour}:{minute:02d}" if hour <= 23 and minute <= 59 else match.group(0)

    return RE_LOOSE_AT.sub(loose, RE_DAYPART.sub(daypart, text))


@dataclass(frozen=True)
class EventDraft:
    """Событие до сохранения. Время — в UTC; у события на весь день — полночь по местному."""

    title: str
    start: datetime
    end: datetime
    all_day: bool = False
    location: str = ""
    uid: str | None = None
    recurring: bool = False
    extra: dict = field(default_factory=dict)


def _month(word: str) -> int:
    word = word.lower()
    # «ма» — префикс и «марта», и «мая»: длинные основы проверяем первыми.
    for stem, number in sorted(MONTHS.items(), key=lambda item: -len(item[0])):
        if word.startswith(stem):
            return number
    return 0


def _explicit_day(text: str, today: date) -> tuple[date | None, str]:
    """«25.12», «25.12.2026», «5 декабря» → дата; прошедшая без года уезжает на следующий год.

    Невозможная дата («31.02») — ValueError: молча подставить другой день хуже, чем переспросить.
    """
    for regex, month_of in ((RE_WORD_DATE, _month), (RE_NUMERIC_DATE, int)):
        match = regex.search(text)
        if not match:
            continue
        day, month = int(match.group(1)), month_of(match.group(2))
        year = match.group(3)
        if year:
            found = date(int(year) + (2000 if len(year) == 2 else 0), month, day)
        else:
            found = date(today.year, month, day)
            if found < today:
                found = date(today.year + 1, month, day)
        return found, text[: match.start()] + text[match.end():]
    if RE_TODAY.search(text):
        return today, RE_TODAY.sub("", text, count=1)
    return None, text


def _duration(text: str) -> tuple[int | None, tuple[int, int] | None, str]:
    """(минуты из «на 2 часа», (час, минута) из «до 18:30», остаток текста)."""
    minutes = until = None
    match = RE_FOR.search(text)
    if match:
        amount = float((match.group(1) or "1").replace(",", "."))
        minutes = int(amount * (60 if match.group(2).lower().startswith("час") else 1))
        text = text[: match.start()] + text[match.end():]
    match = RE_UNTIL.search(text)
    if match:
        hour, minute = int(match.group(1)), int(match.group(2) or 0)
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            until = (hour, minute)
            text = text[: match.start()] + text[match.end():]
    return minutes, until, text


def _title(text: str) -> str:
    cleaned = re.sub(r"\s{2,}", " ", text).strip(" ,.:;-—«»\"")
    cleaned = re.sub(r"\s+(в|на|с|к)$", "", cleaned, flags=re.I).strip()
    cleaned = RE_LEADING_PREPOSITION.sub("", cleaned).strip()     # «на бильярд» → «бильярд»
    return (cleaned[:1].upper() + cleaned[1:])[:200] if cleaned else "Событие"


RE_ACCUSATIVE = re.compile(r"^(\w{3,}?)(у|ю)(?=\s|$)")


def nominative(title: str) -> str:
    """После «добавь/запланируй» первое слово в винительном: «встречу» → «встреча»,
    «лекцию» → «лекция». Трогаем только женские -у/-ю, остальное оставляем как есть."""
    match = RE_ACCUSATIVE.match(title)
    if not match or not re.search(r"[кчгтрдбнвшжщзлмсп]$|и$", match.group(1), re.I):
        return title
    ending = "я" if match.group(2) == "ю" else "а"
    return match.group(1) + ending + title[match.end():]


def parse_event(text: str, tz: tzinfo, now: datetime | None = None) -> EventDraft | None:
    """Черновик события из фразы или None, если дату не понять."""
    now = (now or datetime.now(timezone.utc)).astimezone(tz)
    text = _normalize_time(text)
    all_day = bool(RE_ALL_DAY.search(text))
    rest = RE_ALL_DAY.sub("", text)
    minutes, until, rest = _duration(rest)

    try:
        day, rest = _explicit_day(rest, now.date())
    except ValueError:
        return None
    has_time = RE_AT.search(rest) is not None
    if day is not None:
        match = RE_AT.search(rest)
        if match and 0 <= int(match.group(1)) <= 23 and 0 <= int(match.group(2) or 0) <= 59:
            moment = datetime.combine(day, time(int(match.group(1)), int(match.group(2) or 0)), tz)
            rest = rest[: match.start()] + rest[match.end():]
        else:
            moment, all_day = datetime.combine(day, time(0), tz), True
    else:
        when, _every, rest = parse(rest, now=now, tz=tz)
        if when is None:
            return None
        moment = when.astimezone(tz)
        if not has_time and moment.hour == 9 and moment.minute == 0 and not RE_FOR.search(text):
            # timeparse ставит 9:00 на «завтра» без часа; для календаря это событие на день.
            all_day = all_day or "через" not in text.lower()

    if all_day:
        start = datetime.combine(moment.date(), time(0), tz)
        end = start + timedelta(days=1)
    else:
        start = moment
        if until is not None:
            end = start.replace(hour=until[0], minute=until[1])
            if end <= start:
                end += timedelta(days=1)
        else:
            end = start + timedelta(minutes=min(minutes or DEFAULT_MINUTES, MAX_MINUTES))
    return EventDraft(_title(rest), start.astimezone(timezone.utc), end.astimezone(timezone.utc),
                      all_day=all_day)
