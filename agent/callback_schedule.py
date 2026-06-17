"""
Deterministic callback schedule inference from Hindi / Hinglish phrases (IST).

Used by the live agent, LLM backfill, and callback scheduler.
"""
from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")

_CALLBACK_HINT = re.compile(
    r"(?:call\s*back|callback|baad\s*me(?:in)?|call\s*kijiye|call\s*karo|call\s*kar(?:na|o)?|"
    r"कॉल\s*बैक|बाद\s*में|कॉल\s*कर(?:ना|िए|ो)?|फिर\s*से\s*कॉल)",
    re.IGNORECASE,
)

_HINDI_NUMBERS = {
    "ek": 1,
    "do": 2,
    "teen": 3,
    "char": 4,
    "paanch": 5,
    "panch": 5,
    "chhe": 6,
    "che": 6,
    "saat": 7,
    "aath": 8,
    "ath": 8,
    "nau": 9,
    "das": 10,
    "gyarah": 11,
    "barah": 12,
}

_RELATIVE_DELAYS: list[tuple[re.Pattern[str], timedelta]] = [
    (re.compile(r"(?:adhe|aadhe|half)\s*(?:ghante|hour)", re.I), timedelta(minutes=30)),
    (re.compile(r"thodi\s*(?:der|dair|samay)", re.I), timedelta(minutes=15)),
    (re.compile(r"(?:ek|1)\s*(?:ghante|hour|ghanta)", re.I), timedelta(hours=1)),
    (re.compile(r"(?:do|2)\s*(?:ghante|hours?|ghanta)", re.I), timedelta(hours=2)),
    (re.compile(r"(?:teen|3)\s*(?:ghante|hours?|ghanta)", re.I), timedelta(hours=3)),
    (re.compile(r"(\d+)\s*(?:minute|min|minut)s?\s*(?:baad|ke\s*baad|me(?:in)?)", re.I), None),
    (re.compile(r"(\d+)\s*(?:ghante|hours?|ghanta)s?\s*(?:baad|ke\s*baad|me(?:in)?)", re.I), None),
]

_SAME_TIME_TOMORROW = re.compile(
    r"(?:kal\s*)?(?:isi|same|yehi|yahi)\s*(?:time|samay|waqt)",
    re.I,
)
_KAL_AAJ_PART = re.compile(
    r"\b(kal|aaj|tomorrow|today)\b.*?\b(subah|dopahar|shaam|morning|afternoon|evening)\b",
    re.I,
)
_KAL_TIME = re.compile(
    r"\b(?:kal|aaj|tomorrow|today)\b.*?"
    r"(?:(\d{1,2})\s*(?:baje|baj|pm|am|oclock|o'clock)|"
    r"(ek|do|teen|char|paanch|panch|chhe|che|saat|aath|ath|nau|das|gyarah|barah)\s*(?:baje|baj))",
    re.I,
)
_TIME_ONLY = re.compile(
    r"(?:(\d{1,2})\s*(?:baje|baj|pm|am)|"
    r"(ek|do|teen|char|paanch|panch|chhe|che|saat|aath|ath|nau|das|gyarah|barah)\s*(?:baje|baj))",
    re.I,
)
_EXPLICIT_DATETIME = re.compile(
    r"(\d{1,2})[-/](\d{1,2})[-/](\d{2,4})\s+(\d{1,2}):(\d{2})",
)

_PART_OF_DAY_HOUR = {
    "subah": 10,
    "morning": 10,
    "dopahar": 14,
    "afternoon": 14,
    "shaam": 18,
    "evening": 18,
}


def _now_ist(reference: datetime | None = None) -> datetime:
    if reference is None:
        return datetime.now(IST)
    if reference.tzinfo is None:
        return reference.replace(tzinfo=IST)
    return reference.astimezone(IST)


def _as_schedule(ref: datetime, target: datetime) -> tuple[date, time]:
    target = target.astimezone(IST)
    return target.date(), target.time().replace(microsecond=0)


def _normalize_baje_hour(hour: int, text: str) -> int:
    """Map Hindi 'baje' clock to 24h — default daytime PM unless subah/morning."""
    if re.search(r"\b(subah|morning|savere)\b", text, re.I):
        return hour % 24
    if re.search(r"\b(raat|night|rati)\b", text, re.I):
        if 1 <= hour <= 11:
            return hour + 12
        return hour % 24
    if hour == 12:
        return 12
    if 1 <= hour <= 11:
        return hour + 12
    return hour % 24


def _parse_hour_token(digit: str | None, word: str | None) -> int | None:
    if digit:
        hour = int(digit)
        return hour if 0 <= hour <= 23 else None
    if word:
        word = word.lower()
        if word in _HINDI_NUMBERS:
            return _HINDI_NUMBERS[word]
    return None


def _roll_if_past(ref: datetime, candidate: datetime) -> datetime:
    """If candidate is not after ref, bump by one day."""
    if candidate <= ref:
        return candidate + timedelta(days=1)
    return candidate


def default_vague_callback(reference: datetime | None = None) -> tuple[date, time]:
    """Fallback when no schedule can be parsed — two hours from reference."""
    ref = _now_ist(reference)
    return _as_schedule(ref, ref + timedelta(hours=2))


def infer_callback_schedule(
    phrase: str,
    reference: datetime | None = None,
) -> tuple[date, time] | None:
    """
    Parse a Hindi/Hinglish callback phrase into (date, time) in IST.
    Returns None when the phrase does not contain a schedulable hint.
    """
    if not phrase or not phrase.strip():
        return None

    text = phrase.strip()
    normalized = re.sub(r"\s+", " ", text)
    ref = _now_ist(reference)

    explicit = _EXPLICIT_DATETIME.search(normalized)
    if explicit:
        day, month, year, hour, minute = explicit.groups()
        year = int(year)
        if year < 100:
            year += 2000
        try:
            target = datetime(year, int(month), int(day), int(hour), int(minute), tzinfo=IST)
            return _as_schedule(ref, target)
        except ValueError:
            pass

    if _SAME_TIME_TOMORROW.search(normalized):
        tomorrow = (ref + timedelta(days=1)).replace(
            hour=ref.hour, minute=ref.minute, second=0, microsecond=0
        )
        return _as_schedule(ref, tomorrow)

    for pattern, delta in _RELATIVE_DELAYS:
        match = pattern.search(normalized)
        if not match:
            continue
        if delta is None:
            amount = int(match.group(1))
            fragment = match.group(0).lower()
            if any(token in fragment for token in ("ghante", "hour", "ghanta")):
                delta = timedelta(hours=amount)
            else:
                delta = timedelta(minutes=amount)
        return _as_schedule(ref, ref + delta)

    part_match = _KAL_AAJ_PART.search(normalized)
    if part_match:
        day_word = part_match.group(1).lower()
        part = part_match.group(2).lower()
        hour = _PART_OF_DAY_HOUR.get(part, 10)
        base = ref.date()
        if day_word in {"kal", "tomorrow"}:
            base = base + timedelta(days=1)
        candidate = datetime.combine(base, time(hour, 0), tzinfo=IST)
        if day_word in {"aaj", "today"}:
            candidate = _roll_if_past(ref, candidate)
        return _as_schedule(ref, candidate)

    kal_time = _KAL_TIME.search(normalized)
    if kal_time:
        hour = _parse_hour_token(kal_time.group(1), kal_time.group(2))
        if hour is not None:
            hour = _normalize_baje_hour(hour, normalized)
            day_offset = 1 if re.search(r"\b(kal|tomorrow)\b", normalized, re.I) else 0
            base = ref.date() + timedelta(days=day_offset)
            candidate = datetime.combine(base, time(hour % 24, 0), tzinfo=IST)
            if day_offset == 0:
                candidate = _roll_if_past(ref, candidate)
            return _as_schedule(ref, candidate)

    if re.search(r"\b(kal|tomorrow)\b", normalized, re.I) and not _TIME_ONLY.search(normalized):
        candidate = datetime.combine(ref.date() + timedelta(days=1), time(10, 0), tzinfo=IST)
        return _as_schedule(ref, candidate)

    if re.search(r"\b(aaj|today)\b", normalized, re.I) and re.search(
        r"\b(shaam|evening|dopahar|afternoon|subah|morning)\b", normalized, re.I
    ):
        part_match = re.search(
            r"\b(subah|dopahar|shaam|morning|afternoon|evening)\b", normalized, re.I
        )
        part = part_match.group(1).lower() if part_match else "shaam"
        hour = _PART_OF_DAY_HOUR.get(part, 18)
        candidate = datetime.combine(ref.date(), time(hour, 0), tzinfo=IST)
        candidate = _roll_if_past(ref, candidate)
        return _as_schedule(ref, candidate)

    return None


def extract_callback_phrase_from_transcript(transcript: str) -> str | None:
    """Return the last USER line that looks like a callback scheduling request."""
    if not transcript:
        return None

    candidates: list[str] = []
    for line in transcript.splitlines():
        text = line.strip()
        if not text:
            continue
        upper = text.upper()
        if upper.startswith("USER:"):
            content = text[5:].strip()
        elif upper.startswith("AGENT:") or upper.startswith("ASSISTANT:"):
            continue
        else:
            content = text
        if _CALLBACK_HINT.search(content):
            candidates.append(content)

    return candidates[-1] if candidates else None


def callback_datetime_ist(cb_date: date, cb_time: time) -> datetime:
    return datetime.combine(cb_date, cb_time, tzinfo=IST)


def is_callback_due(
    cb_date: date | None,
    cb_time: time | None,
    reference: datetime | None = None,
) -> bool:
    if cb_date is None or cb_time is None:
        return False
    ref = _now_ist(reference)
    return callback_datetime_ist(cb_date, cb_time) <= ref
