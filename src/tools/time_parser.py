"""Natural language time expression parser.

Converts expressions like 'in 2 hours', 'tomorrow at 9am', 'next Monday at 3pm'
to ISO datetime strings. Used as a helper for the LLM when scheduling reminders.
"""

from __future__ import annotations

import functools
import re
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta, timezone, tzinfo
from zoneinfo import ZoneInfo

_default_tz = ZoneInfo("UTC")


def set_default_timezone(tz_name: str) -> None:
    """Set the default timezone used by parse_time when no explicit time is given."""
    global _default_tz
    _default_tz = ZoneInfo(tz_name)


# Day name → weekday number (Monday=0)
DAY_NAMES = {
    "monday": 0,
    "tuesday": 1,
    "wednesday": 2,
    "thursday": 3,
    "friday": 4,
    "saturday": 5,
    "sunday": 6,
    "mon": 0,
    "tue": 1,
    "tues": 1,
    "wed": 2,
    "thu": 3,
    "thur": 3,
    "thurs": 3,
    "fri": 4,
    "sat": 5,
    "sun": 6,
}

UNIT_SECONDS = {
    "second": 1,
    "seconds": 1,
    "sec": 1,
    "secs": 1,
    "s": 1,
    "minute": 60,
    "minutes": 60,
    "min": 60,
    "mins": 60,
    "m": 60,
    "hour": 3600,
    "hours": 3600,
    "hr": 3600,
    "hrs": 3600,
    "h": 3600,
    "day": 86400,
    "days": 86400,
    "d": 86400,
    "week": 604800,
    "weeks": 604800,
    "w": 604800,
}

_DAY_WORDS = "|".join(sorted(DAY_NAMES, key=len, reverse=True))
_MONTHS = (
    "january|february|march|april|june|july|august|september|october|november|december"
)
_TIME_12H = re.compile(r"(\d{1,2})(?::(\d{2}))?\s*([ap]\.?m\.?)")
_TIME_24H = re.compile(r"(\d{1,2}):(\d{2})(?!\d)")
_TIME_BARE_HOUR = re.compile(r"(\d{1,2})(?![\w:])")
_DAY_PART = re.compile(
    r"\b(tonight|(?:this|in\s+the)\s+(morning|afternoon|evening))\b"
)
_BARE_CLOCK_TAIL = re.compile(
    r"(?:\s+(?:tomorrow|(?:on\s+|next\s+)?(?:" + _DAY_WORDS + r")))?\s*"
)
_MORE_DURATION = re.compile(r"\s*(?:,\s*)?(?:and\s+)?(\d+)\s+(\w+)")
_CLOCK_LEAD = re.compile(r"[\s,]*(?:at\s+)?")
_DAY_AFTER_TIME = re.compile(
    r"[\s,]*(?:on\s+)?(?:(tomorrow)|(?:next\s+)?(" + _DAY_WORDS + r"))\b"
)
_CONTINUES_TIME = re.compile(
    r"[\s,]*(?:(?:and|at|on|by)\s+)?(?:the\s+)?"
    + r"(?:\d|(?:an?\s+)?(?:half|quarter)\b|(?:tomorrow|noon|midnight)\b"
    + r"|(?:(?:next|this)\s+)?(?:" + _DAY_WORDS + r")\b"
    + r"|(?:next|this)\s+(?:week|weekend|month|year)\b|(?:" + _MONTHS
    + r")\b|may\s+\d)"
)

# Abbreviations are not reliable identifiers for time zones. EST/ET are
# explicitly treated as the colloquial US Eastern zone (including DST); other
# common abbreviations are rejected rather than guessed or silently ignored.
_ZONE_ALIASES = {"est": "America/New_York", "et": "America/New_York"}
_ZONE_ALIASES.update({"utc": "UTC", "gmt": "UTC"})
_AMBIGUOUS_ZONE_ABBREVIATIONS = {
    "ast", "bst", "cst", "ist", "mst", "pst", "adt", "cdt", "edt", "mdt", "pdt"
}
_IANA_ZONE_SUFFIX = re.compile(
    r"(?:\s+in)?\s+([a-z_+-]+(?:/[a-z0-9_+.-]+)+)$", re.IGNORECASE
)
_NAMED_ZONE_SUFFIX = re.compile(
    r"\s+(?:in\s+)?(new\s+york|eastern)(?:\s+time)?$", re.IGNORECASE
)
# "Eastern" names New York only on its own: "Australian Eastern Time" is another zone.
_FOREIGN_EASTERN_PREFIX = re.compile(r"(?:^|\s)(?:australian|australia|aus|aussie)$", re.IGNORECASE)
# UTC or GMT offsets: UTC+2, UTC+02, UTC+0530, UTC+5:30, UTC +05:30.
_UTC_OFFSET_SUFFIX = re.compile(r"\s+(?:in\s+)?(?:utc|gmt)\s?([+-])\s?(\S*)$", re.IGNORECASE)
# An ISO-style offset with no zone name: "tomorrow at 9am +02:00".
_BARE_OFFSET_SUFFIX = re.compile(r"\s+(?:in\s+)?([+-])(\d{2}:\d{2})$", re.IGNORECASE)
_OFFSET_VALUE = re.compile(r"(\d{1,2})(?::([0-5]\d))?|(\d{2})([0-5]\d)")
# A trailing "<word> time" names a zone ("Pacific Time", "India Standard Time")
# unless the word says something else: a duration ("in 2 hours time"), the bot's
# own zone ("local time") or no zone at all ("the same time", "on time").
_WORD_TIME_SUFFIX = re.compile(r"\s+(?:in\s+)?([a-z]+)\s+time$", re.IGNORECASE)
_NOT_ZONE_TIME_WORDS = frozenset(UNIT_SECONDS) | {
    "local", "my", "your", "our", "their", "his", "her", "server", "bot", "same",
    "this", "that", "the", "on", "in", "at", "any", "some", "due", "what",
    "lunch", "dinner", "breakfast", "tea", "bed", "nap", "free", "spare",
}
# Words that name a zone in lowercase "<word> time" tails; a capitalized word
# ("Tokyo time", "India Standard Time") counts as a zone name on its own.
_ZONE_NAME_WORDS = frozenset({
    "pacific", "mountain", "central", "atlantic", "alaska", "alaskan", "hawaii", "hawaiian",
    "aleutian", "newfoundland", "arizona", "standard", "daylight", "summer", "winter",
    "european", "greenwich", "universal", "coordinated", "british", "irish", "western",
    "india", "indian", "china", "chinese", "japan", "japanese", "korea", "korean",
    "australian", "zulu",
})
# US region names used alone as a zone: "9am Pacific".
_BARE_REGION_SUFFIX = re.compile(
    r"\s+(?:in\s+)?(pacific|mountain|central|atlantic|alaska|alaskan|hawaii|hawaiian)$",
    re.IGNORECASE,
)
_ZONE_PHRASE_STOP_WORDS = frozenset(DAY_NAMES) | {
    "in", "at", "on", "by", "today", "tomorrow", "tonight", "noon", "midnight",
    "morning", "afternoon", "evening", "night", "next", "this", "am", "pm",
}
_ABBREVIATION_SUFFIX = re.compile(r"\s+(?:in\s+)?([a-z]{2,5})$", re.IGNORECASE)
_EXPLICIT_ZONE_PHRASE = re.compile(r"\s+in\s+([a-z][a-z0-9_+./ -]*)$", re.IGNORECASE)
# Before a zone suffix this release adds (a UTC offset, "<alias> time"), the time is
# parsed strictly: text the clock grammar leaves unused is refused instead of being
# tolerated as prose, so a place, a zone or a second offset there is never dropped.
_STRICT_LEFTOVER: ContextVar[bool] = ContextVar("time_parser_strict_leftover", default=False)
# Words that may trail a time without naming anything: "in 2 hours time", "at the same
# time", "2 hours from now".
_HARMLESS_LEFTOVER = re.compile(
    r"[\s,.;]*(?:(?:time|from|now|at|the|same)\b[\s,.;]*)*", re.IGNORECASE
)
# Strict mode: between a day and its "at" clock only a day part may stand ("Friday
# evening at 9pm"), never other words, and every capture runs across line breaks. The
# day part keeps its meaning: it is read with the clock, never dropped.
_STRICT_AT_CLOCK = re.compile(
    r"[\s,]*(?:((?:this\s+|in\s+the\s+)?(?:morning|afternoon|evening|night))[\s,]+)?at\s+(.+)",
    re.DOTALL,
)


# Outside strict mode only a day part directly before the "at" is carried along.
_DAY_PART_BEFORE_AT = re.compile(
    r"\b((?:this\s+|in\s+the\s+)?(?:morning|afternoon|evening|night))[\s,]+$", re.IGNORECASE
)

# Only inspect the start of the weekday fallback. A clock in the reminder's
# own text ("friday to check the 5pm backup") is not its scheduled time.
_WEEKDAY_LATER_PART = re.compile(
    r"\W*(?:(?:in\s+the|this|late|early)\s+)*(?:afternoon|evening|night|tonight)\b"
)
_WEEKDAY_TIME_SEPARATOR = r"""(?:[\s,;:.!?()\[\]{}'"“”‘’—]|[-–](?=[-–—\s]))"""
_WEEKDAY_TIME_PREFIX = re.compile(
    rf"{_WEEKDAY_TIME_SEPARATOR}*"
    r"(?P<words>(?:(?:morning|early|late|before|after|around|about|by|until|till|from|between"
    r"|since|past|starting|some\s?time|any\s?time|maybe|roughly|approximately|just|shortly"
    rf"|(?:no|not)\s+(?:later|earlier)\s+than|not){_WEEKDAY_TIME_SEPARATOR}+)*)"
    r"(?=\d|noon\b|midnight\b)"
)
_WEEKDAY_EXPLICIT_CLOCK = re.compile(
    r"(?:\d{1,2}(?::\d{2})?\s*[ap]\.?m|\d{1,2}:\d{2}|noon|midnight)\b"
)
_WEEKDAY_HOUR = r"(?:[01]?\d|2[0-3])(?:-?ish)?"
_WEEKDAY_DASH_JOIN = r"\s*[-–—]\s*"
_WEEKDAY_RANGE_JOIN = rf"(?:{_WEEKDAY_DASH_JOIN}|\s+(?:and|or|to|until|till)\s+)"
_WEEKDAY_DASH_RANGE = re.compile(rf"{_WEEKDAY_HOUR}{_WEEKDAY_DASH_JOIN}")
_WEEKDAY_HOUR_RANGE = re.compile(rf"{_WEEKDAY_HOUR}{_WEEKDAY_RANGE_JOIN}")
# A bare hour needs a time word before it. After any clock qualifiers,
# require the end of the phrase or a recognizable task introduction. Check
# the whole range, so "5 to 10 servers" and "5, then 6 people" stay prose.
_WEEKDAY_BARE_CLOCK = re.compile(
    rf"{_WEEKDAY_HOUR}(?:{_WEEKDAY_RANGE_JOIN}{_WEEKDAY_HOUR})?"
    rf"(?:\s+(?:please|o['’]?clock|{_DAY_PART.pattern}))*"
    r"(?:\s*[.!?,;]*\Z|(?:\s*,\s*then\s+|\s+(?:to|[-–—])\s+)"
    r"(?:call|check|email|leave|meet|remind|restart|review|send|start|stop|text)\b)"
)


def _clock_flags() -> int:
    """Strict mode reads a clock capture to the end, across line breaks."""
    return re.DOTALL if _STRICT_LEFTOVER.get() else 0


def _extract_explicit_timezone(expression: str) -> tuple[str, tzinfo | None, bool]:
    """Remove a recognized trailing zone, rejecting explicit but unsafe zones."""
    text = expression.strip()
    match = _IANA_ZONE_SUFFIX.search(text)
    if match:
        zone_name = match.group(1)
        try:
            iana_zone = ZoneInfo(zone_name)
        except (KeyError, ValueError) as exc:
            raise ValueError(f"Unknown timezone: {zone_name}") from exc
        return _single_zone(text[: match.start()], iana_zone)

    match = _NAMED_ZONE_SUFFIX.search(text)
    if match:
        before = text[: match.start()]
        if match.group(1).lower() == "eastern" and _FOREIGN_EASTERN_PREFIX.search(before):
            raise ValueError(
                f"Unrecognized timezone '{_zone_phrase(text)}'; use an IANA zone "
                "such as Australia/Sydney"
            )
        return _single_zone(before, ZoneInfo("America/New_York"))

    match = _UTC_OFFSET_SUFFIX.search(text) or _BARE_OFFSET_SUFFIX.search(text)
    if match:
        return _single_zone(text[: match.start()], _utc_offset(*match.groups()), strict=True)

    match = _WORD_TIME_SUFFIX.search(text)
    if match:
        word = match.group(1).lower()
        if word in _ZONE_ALIASES:
            return _single_zone(
                text[: match.start()], ZoneInfo(_ZONE_ALIASES[word]), strict=True
            )
        if word in _AMBIGUOUS_ZONE_ABBREVIATIONS:
            raise ValueError(
                f"Timezone abbreviation '{match.group(1)}' is ambiguous or unsupported; "
                "use an IANA zone such as America/New_York"
            )
        if _names_a_zone(match.group(1)):
            raise ValueError(
                f"Unrecognized timezone '{_zone_phrase(text)}'; use an IANA zone "
                "such as America/Los_Angeles"
            )

    if _BARE_REGION_SUFFIX.search(text):
        raise ValueError(
            f"Unrecognized timezone '{_zone_phrase(text)}'; use an IANA zone "
            "such as America/Los_Angeles"
        )

    match = _ABBREVIATION_SUFFIX.search(text)
    if match:
        abbreviation = match.group(1).lower()
        if abbreviation in _ZONE_ALIASES:
            return _single_zone(text[: match.start()], ZoneInfo(_ZONE_ALIASES[abbreviation]))
        # Only uppercase source tokens are presumed to be explicit abbreviations;
        # ordinary prose tails retain the parser's historical behavior.
        # AM/PM are clock markers in every case, not timezone abbreviations.
        source_token = text[match.start(1) : match.end(1)]
        if abbreviation not in {"am", "pm", "noon"} and (
            source_token.isupper() or abbreviation in _AMBIGUOUS_ZONE_ABBREVIATIONS
        ):
            raise ValueError(
                f"Timezone abbreviation '{source_token}' is ambiguous or unsupported; "
                "use an IANA zone such as America/New_York"
            )

    # An explicit "in <zone>" clause is not harmless trailing prose. If it
    # was not one of the supported aliases or a valid IANA identifier, fail
    # closed instead of silently scheduling in the configured default zone.
    # A day-part can precede the clock after a day selector ("tomorrow in
    # the morning at 8"). Recognize only a complete clock composition here;
    # arbitrary "in the ..." prose must still be rejected as an unknown zone.
    day_prefix = re.match(
        r"^(?:(?:today|tomorrow|(?:next\s+)?(?:" + _DAY_WORDS + r"))\s+)?",
        text, re.IGNORECASE,
    )
    if day_prefix:
        daypart_clock = _split_time_of_day(text[day_prefix.end():])
        if (
            daypart_clock is not None
            and text[day_prefix.end():].lower().startswith("in the ")
            and _BARE_CLOCK_TAIL.fullmatch(daypart_clock[1]) is not None
        ):
            return text, None, False
    # Preserve the established clock-then-daypart composition as well.
    if re.search(
        r"\s+in\s+the\s+(?:morning|afternoon|evening|night)"
        + _BARE_CLOCK_TAIL.pattern + r"$", text, re.IGNORECASE
    ):
        return text, None, False
    match = _EXPLICIT_ZONE_PHRASE.search(text)
    if match:
        raise ValueError(
            f"Unrecognized timezone '{match.group(1).strip()}'; use an IANA zone "
            "such as America/New_York"
        )
    return text, None, False


def _utc_offset(sign: str, value: str) -> timezone:
    """A fixed offset from 'H', 'HH', 'HHMM', 'H:MM' or 'HH:MM' (under 24 hours)."""
    match = _OFFSET_VALUE.fullmatch(value)
    if match is None or int(match.group(1) or match.group(3)) > 23:
        raise ValueError("Invalid timezone offset; use UTC+HH:MM or UTC-HH:MM")
    hours = int(match.group(1) or match.group(3))
    minutes = int(match.group(2) or match.group(4) or 0)
    delta = timedelta(hours=hours, minutes=minutes)
    return timezone(-delta if sign == "-" else delta)


def _ends_with_recognized_zone(text: str) -> bool:
    """True when the text still ends with an explicit zone this parser knows.

    Only recognition, never rejection: ordinary clock, day and duration words
    (and uppercase tokens such as FRI) are not zones here.
    """
    if _IANA_ZONE_SUFFIX.search(text):
        return True  # _single_zone has already refused an unknown IANA name.
    if _NAMED_ZONE_SUFFIX.search(text):
        return True
    if _UTC_OFFSET_SUFFIX.search(text) or _BARE_OFFSET_SUFFIX.search(text):
        return True
    for pattern in (_WORD_TIME_SUFFIX, _ABBREVIATION_SUFFIX):
        match = pattern.search(text)
        if match:
            word = match.group(1).lower()
            if word in _ZONE_ALIASES or word in _AMBIGUOUS_ZONE_ABBREVIATIONS:
                return True
    return False


def _names_a_zone(word: str) -> bool:
    """Whether the word before a trailing "time" names a zone ("Pacific Time").

    A lowercase IANA city ("tokyo time") names one just as its capitalized form
    does, so it is refused the same way instead of being dropped as prose (#855).
    """
    lowered = word.lower()
    return lowered not in _NOT_ZONE_TIME_WORDS and (
        word[0].isupper() or lowered in _ZONE_NAME_WORDS or lowered in _iana_city_words()
    )


@functools.cache
def _iana_city_words() -> frozenset[str]:
    """Single-word place names from the IANA zone list (Tokyo, Paris, Chicago...)."""
    from zoneinfo import available_timezones

    return frozenset(
        place.lower() for place in (name.rsplit("/", 1)[-1] for name in available_timezones())
        if place.isalpha()
    )


def _single_zone(
    rest: str, zone: tzinfo, *, strict: bool = False,
) -> tuple[str, tzinfo, bool]:
    """The text before a recognized zone, refusing a second zone in front of it:
    a recognized one, or a zone phrase this parser rejects ("Pacific Time").

    ``strict`` marks a suffix this release adds; parse_time then reads the time in
    front of it strictly (see _STRICT_LEFTOVER)."""
    rest = rest.strip()
    iana = _IANA_ZONE_SUFFIX.search(rest)
    if iana:
        # An IANA-shaped name fails closed even when it is misspelled.
        try:
            ZoneInfo(iana.group(1))
        except (KeyError, ValueError) as exc:
            raise ValueError(f"Unknown timezone: {iana.group(1)}") from exc
    if _ends_with_recognized_zone(rest):
        raise ValueError("Conflicting timezones; give only one")
    match = _WORD_TIME_SUFFIX.search(rest)
    if (match and _names_a_zone(match.group(1))) or _BARE_REGION_SUFFIX.search(rest):
        raise ValueError(
            f"Unrecognized timezone '{_zone_phrase(rest)}'; use an IANA zone "
            "such as America/Los_Angeles"
        )
    return rest, zone, strict


def _zone_phrase(text: str) -> str:
    """The trailing words that name a zone, for error messages."""
    words: list[str] = []
    for word in reversed(text.split()):
        if not word.isalpha() or word.lower() in _ZONE_PHRASE_STOP_WORDS:
            break
        words.append(word)
    return " ".join(reversed(words))


def _split_time_of_day(text: str) -> tuple[tuple[int, int], str] | None:
    """Return a leading clock time and the unconsumed text."""
    text = text.strip().lower()
    parts = list(_DAY_PART.finditer(text))
    period = None
    if parts:
        periods = {"am" if part.group(2) == "morning" else "pm" for part in parts}
        if len(periods) != 1:
            raise ValueError("Contradictory time-of-day phrases")
        period = periods.pop()
        # Remove only recognized day parts, leaving the existing closed clock
        # tail grammar responsible for all remaining words. A leading day part
        # may introduce its clock with 'at' (this evening at 8).
        leading_part = parts[0].start() == 0
        text = _DAY_PART.sub("", text).strip()
        if leading_part:
            text = re.sub(r"^at\s+", "", text)

    def with_period(hour: int, minute: int, *, explicit: bool = False) -> tuple[int, int]:
        if period is None:
            return hour, minute
        if explicit or hour == 0 or hour > 12:
            actual = "am" if hour < 12 else "pm"
            if actual != period:
                raise ValueError("Clock time contradicts the time-of-day phrase")
            return hour, minute
        return hour % 12 + (12 if period == "pm" else 0), minute

    m = re.match(r"(noon|midnight)\b", text)
    if m:
        rest = text[m.end() :]
        if _BARE_CLOCK_TAIL.fullmatch(rest) is None:
            raise ValueError(f"Cannot parse time expression: '{text}'")
        if m.group(1) == "noon":
            return with_period(12, 0, explicit=True), rest
        # An internal sentinel, never a numeric clock: midnight ends the
        # selected calendar day. _at_clock carries it into the following day.
        return (-1, 0), rest

    # 12-hour: 9am, 9:30pm, 9:30 am, 9:30 a.m.
    m = _TIME_12H.match(text)
    if m:
        hour = int(m.group(1))
        minute = int(m.group(2) or 0)
        if not 1 <= hour <= 12:
            raise ValueError("AM/PM clock hours must be between 1 and 12")
        meridiem = m.group(3).replace(".", "")
        if meridiem == "pm" and hour != 12:
            hour += 12
        elif meridiem == "am" and hour == 12:
            hour = 0
        return with_period(hour, minute, explicit=True), text[m.end() :]

    # 24-hour: 17:00, 09:30
    m = _TIME_24H.match(text)
    if m:
        rest = text[m.end() :]
        # Bare clocks must not inherit the historical 12-hour prose tolerance.
        # Recognized day parts above are consumed explicitly, never ignored.
        # Validate here so every caller enforces the same closed tail grammar;
        # callers still reject a second day after an already selected day.
        if _BARE_CLOCK_TAIL.fullmatch(rest) is None:
            raise ValueError(f"Cannot parse time expression: '{text}'")
        return with_period(int(m.group(1)), int(m.group(2))), rest

    if period is not None:
        m = _TIME_BARE_HOUR.match(text)
        if m:
            hour = int(m.group(1))
            rest = text[m.end() :]
            if _BARE_CLOCK_TAIL.fullmatch(rest) is None:
                # A duration component ('30 minutes tonight') is not a clock.
                # Let the duration parser consume it rather than stealing its
                # number just because a day part appears later in the text.
                return None
            if not 1 <= hour <= 12:
                raise ValueError(f"Cannot parse time expression: '{text}'")
            return with_period(hour, 0), rest

    # Bare hour: "9" — too ambiguous, skip
    return None


def _local(instant: datetime, tz) -> datetime:
    return instant.astimezone(UTC).astimezone(tz)


def _at_clock(day: datetime, hour: int, minute: int) -> datetime:
    if hour == -1:
        day += timedelta(days=1)
        hour = 0
    local_time = day.replace(hour=hour, minute=minute, second=0, microsecond=0, fold=0)
    return _local(local_time, day.tzinfo)


def _reject_unused(rest: str, expression: str) -> None:
    if _CONTINUES_TIME.match(rest):
        raise ValueError(
            f"Cannot parse time expression: '{expression}' — could not use "
            f"'{rest.strip(' ,')}'. Try formats like: 'in 1 hour 30 minutes', "
            "'tomorrow at 9am', 'next Monday at 3pm', 'at 5pm tomorrow'"
        )
    if _STRICT_LEFTOVER.get() and not _HARMLESS_LEFTOVER.fullmatch(rest):
        raise ValueError(
            f"Cannot parse time expression: '{expression}' — '{rest.strip(' ,')}' is not "
            "part of the time. With a UTC offset or '<zone> time', give only the time and "
            "that one timezone, such as 'tomorrow at 9am UTC+2'"
        )


def _clock_then_day(now: datetime, hit, expression: str) -> datetime:
    (hour, minute), rest = hit
    day = _DAY_AFTER_TIME.match(rest)
    if day:
        target = (
            now + timedelta(days=1)
            if day.group(1)
            else _next_weekday(now, DAY_NAMES[day.group(2)])
        )
        _reject_unused(rest[day.end() :], expression)
        return _at_clock(target, hour, minute)
    _reject_unused(rest, expression)
    result = _at_clock(now, hour, minute)
    if result.astimezone(UTC) > now.astimezone(UTC):
        return result
    # A clock-only request means the next occurrence, including the second
    # occurrence of a repeated DST hour. Compare instants, not same-zone wall
    # times (datetime's latter comparison deliberately ignores fold).
    repeated = _local(result.replace(fold=1), now.tzinfo)
    if repeated.astimezone(UTC) > now.astimezone(UTC):
        return repeated
    return _at_clock(now + timedelta(days=1), hour, minute)


def _with_day_part(part: str, clock: str) -> str:
    """A clock and the day part named before its "at", as the clock grammar reads them."""
    if not part.endswith("night"):
        return f"{part if part.startswith(('this', 'in')) else f'in the {part}'} at {clock}"
    hour = re.match(r"(\d{1,2})(?!\d)", clock)
    if (
        hour is None or not 1 <= int(hour.group(1)) <= 12
        or _TIME_12H.match(clock) or _DAY_PART.search(clock)
    ):
        return clock  # 9pm, 21:00 and "5:30 in the evening" already say which half
    if 6 <= int(hour.group(1)) <= 11:
        return f"in the evening at {clock}"
    raise ValueError(f"Cannot parse time: night at {clock}. Say am or pm, such as '11pm'")


def _weekday_has_unused_time(rest: str) -> bool:
    if _WEEKDAY_LATER_PART.match(rest):
        return True
    prefix = _WEEKDAY_TIME_PREFIX.match(rest)
    if prefix is None:
        return False
    clock = prefix.end()
    if _WEEKDAY_EXPLICIT_CLOCK.match(rest, clock):
        return True
    has_time_word = bool(prefix["words"])
    # A range can put its explicit clock at the end ("5-6pm", "between 5 and 6pm").
    range_pattern = _WEEKDAY_HOUR_RANGE if has_time_word else _WEEKDAY_DASH_RANGE
    start = range_pattern.match(rest, clock)
    if start and _WEEKDAY_EXPLICIT_CLOCK.match(rest, start.end()):
        return True
    return has_time_word and _WEEKDAY_BARE_CLOCK.match(rest, clock) is not None


def _time_after_day(rest: str, expression: str) -> tuple[int, int]:
    lead = re.match(r"\s+(?:at\s+)?", rest)
    hit = _split_time_of_day(rest[lead.end() :]) if lead else None
    if hit is None:
        clock_text = None
        if _STRICT_LEFTOVER.get():
            strict = _STRICT_AT_CLOCK.match(rest)
            if strict:
                part, clock_text = strict.groups()
                if part:
                    clock_text = _with_day_part(part, clock_text)
        else:
            found = re.search(r"at\s+(.+)", rest)
            if found:
                clock_text = found.group(1)
                # "Friday evening at 9:00": the day part keeps its meaning, read
                # with the clock in the grammar's own form, as strict mode does.
                before = _DAY_PART_BEFORE_AT.search(rest[: found.start()])
                if before:
                    clock_text = _with_day_part(before.group(1).lower(), clock_text)
        if clock_text is not None:
            hit = _split_time_of_day(clock_text)
            if hit is None:
                raise ValueError(f"Cannot parse time: {clock_text}")
    if hit is None:
        _reject_unused(rest, expression)
        if _weekday_has_unused_time(rest):
            raise ValueError(
                f"Cannot parse time expression: '{expression}' — could not use "
                f"'{rest.strip(' ,')}'. Give the day and a clock time, such as 'friday at 7pm'"
            )
        return 9, 0
    _reject_unused(hit[1], expression)
    return hit[0]


def _next_weekday(now: datetime, target_weekday: int) -> datetime:
    """Return the next occurrence of target_weekday after now."""
    days_ahead = target_weekday - now.weekday()
    if days_ahead <= 0:
        days_ahead += 7
    return now + timedelta(days=days_ahead)


def parse_time(expression: str, now: datetime | None = None) -> str:
    """Parse a natural language time expression into an ISO datetime string."""
    expression, explicit_tz, strict = _extract_explicit_timezone(expression)
    token = _STRICT_LEFTOVER.set(strict)
    try:
        return _parse_in_zone(expression, now, explicit_tz)
    finally:
        _STRICT_LEFTOVER.reset(token)


def _parse_in_zone(expression: str, now: datetime | None, explicit_tz: tzinfo | None) -> str:
    tz = explicit_tz or _default_tz
    if now is None:
        now = datetime.now(tz)
    elif now.tzinfo is None:
        now = now.replace(tzinfo=tz)
    elif explicit_tz is not None:
        now = now.astimezone(explicit_tz)
    text = expression.strip().lower()

    m = re.match(r"in\s+(\d+)\s+(\w+)", text)
    if m:
        days = seconds = 0
        clock = None
        elapsed_units = False
        while m:
            amount, unit = int(m.group(1)), m.group(2)
            if unit not in UNIT_SECONDS:
                raise ValueError(f"Unknown time unit: {unit}")
            if UNIT_SECONDS[unit] >= 86400:
                days += amount * UNIT_SECONDS[unit] // 86400
            else:
                elapsed_units = True
                seconds += amount * UNIT_SECONDS[unit]
            pos = m.end()
            lead = _CLOCK_LEAD.match(text, pos)
            clock = _split_time_of_day(text[lead.end() :]) if lead is not None else None
            if clock:
                break
            m = _MORE_DURATION.match(text, pos)
        if clock:
            if elapsed_units:
                raise ValueError(
                    f"Cannot parse time expression: '{expression}' — a clock time can "
                    "follow days or weeks ('in 2 days at 9am'), not hours or minutes"
                )
            _reject_unused(clock[1], expression)
            return _at_clock(now + timedelta(days=days), *clock[0]).isoformat()
        _reject_unused(text[pos:], expression)
        result = now
        if days:
            result = _local((now + timedelta(days=days)).replace(fold=0), now.tzinfo)
        if seconds:
            result = _local(result.astimezone(UTC) + timedelta(seconds=seconds), now.tzinfo)
        return result.isoformat()

    if text.startswith("tomorrow"):
        time_part = re.sub(r"^tomorrow\s*(at\s*)?", "", text).strip()
        if time_part:
            hit = _split_time_of_day(time_part)
            if hit is None:
                raise ValueError(f"Cannot parse time: {time_part}")
            _reject_unused(hit[1], expression)
            hour, minute = hit[0]
        else:
            hour, minute = 9, 0
        return _at_clock(now + timedelta(days=1), hour, minute).isoformat()

    if text.startswith("today"):
        time_part = re.sub(r"^today\s*(at\s*)?", "", text).strip()
        if time_part:
            hit = _split_time_of_day(time_part)
            if hit is None:
                raise ValueError(f"Cannot parse time: {time_part}")
            _reject_unused(hit[1], expression)
            hour, minute = hit[0]
        else:
            raise ValueError("'today' requires a time (e.g. 'today at 5pm')")
        return _at_clock(now, hour, minute).isoformat()

    m = re.match(r"next\s+(\w+)", text)
    if m and m.group(1) in DAY_NAMES:
        target_day = _next_weekday(now, DAY_NAMES[m.group(1)])
        rest = text[m.end() :]
        at = re.match(r"\s+at\s+(.+)", rest, _clock_flags())
        if at:
            hit = _split_time_of_day(at.group(1))
            if hit is None:
                raise ValueError(f"Cannot parse time: {at.group(1)}")
            _reject_unused(hit[1], expression)
            hour, minute = hit[0]
        else:
            hour, minute = _time_after_day(rest, expression)
        return _at_clock(target_day, hour, minute).isoformat()

    first_word = text.split()[0] if text.split() else ""
    if first_word in DAY_NAMES:
        target_day = _next_weekday(now, DAY_NAMES[first_word])
        hour, minute = _time_after_day(text[len(first_word) :], expression)
        return _at_clock(target_day, hour, minute).isoformat()

    m = re.match(r"at\s+(.+)", text, _clock_flags())
    if m:
        hit = _split_time_of_day(m.group(1))
        if hit is None:
            raise ValueError(f"Cannot parse time: {m.group(1)}")
        return _clock_then_day(now, hit, expression).isoformat()

    hit = _split_time_of_day(text)
    if hit:
        return _clock_then_day(now, hit, expression).isoformat()

    raise ValueError(
        f"Cannot parse time expression: '{expression}'. "
        "Try formats like: 'in 30 minutes', 'tomorrow at 9am', "
        "'next Monday at 3pm', 'at 5pm'"
    )
