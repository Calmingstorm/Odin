"""C4 day-part grammar, exact local instants, and legacy grammar boundaries."""
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest

from src.tools.time_parser import parse_time

NY = ZoneInfo("America/New_York")
NOW = datetime(2026, 3, 18, 10, tzinfo=NY)


@pytest.mark.parametrize("expression, expected", [
    ("noon", "2026-03-18T12:00:00-04:00"),
    ("midnight", "2026-03-19T00:00:00-04:00"),
    ("8 tonight", "2026-03-18T20:00:00-04:00"),
    ("8 this evening", "2026-03-18T20:00:00-04:00"),
    ("8 in the evening", "2026-03-18T20:00:00-04:00"),
    ("3 this afternoon", "2026-03-18T15:00:00-04:00"),
    ("3 in the afternoon", "2026-03-18T15:00:00-04:00"),
    ("11 this morning", "2026-03-18T11:00:00-04:00"),
    ("11 in the morning", "2026-03-18T11:00:00-04:00"),
    ("this evening at 8", "2026-03-18T20:00:00-04:00"),
    ("at 8:30 tonight", "2026-03-18T20:30:00-04:00"),
    ("12 in the morning", "2026-03-19T00:00:00-04:00"),
    ("12 this afternoon", "2026-03-18T12:00:00-04:00"),
    ("20:00 tonight", "2026-03-18T20:00:00-04:00"),
    ("08:00 in the morning", "2026-03-19T08:00:00-04:00"),
    ("8 P.M. tonight", "2026-03-18T20:00:00-04:00"),
    ("noon this afternoon", "2026-03-18T12:00:00-04:00"),
    ("midnight tonight", "2026-03-19T00:00:00-04:00"),
    ("midnight in the morning", "2026-03-19T00:00:00-04:00"),
    ("tomorrow at noon", "2026-03-19T12:00:00-04:00"),
    ("tomorrow at midnight", "2026-03-20T00:00:00-04:00"),
    ("today at midnight", "2026-03-19T00:00:00-04:00"),
    ("friday midnight", "2026-03-21T00:00:00-04:00"),
    ("next friday at noon", "2026-03-20T12:00:00-04:00"),
    ("noon tomorrow", "2026-03-19T12:00:00-04:00"),
    ("midnight on friday", "2026-03-21T00:00:00-04:00"),
    ("tomorrow at 8 in the evening", "2026-03-19T20:00:00-04:00"),
    ("8 in the evening tomorrow", "2026-03-19T20:00:00-04:00"),
    ("8 tonight on friday", "2026-03-20T20:00:00-04:00"),
    ("friday this evening at 8", "2026-03-20T20:00:00-04:00"),
    ("in 2 days at noon", "2026-03-20T12:00:00-04:00"),
    ("in 2 days at midnight", "2026-03-21T00:00:00-04:00"),
    ("in 2 days at 8 in the evening", "2026-03-20T20:00:00-04:00"),
])
def test_day_parts_and_days(expression, expected):
    assert parse_time(expression, NOW) == expected


@pytest.mark.parametrize("zone", [
    "ET", "EST", "America/New_York", "in America/New_York", "New York time",
])
@pytest.mark.parametrize("expression, expected", [
    ("8 tonight", "2026-03-18T20:00:00-04:00"),
    ("tomorrow at noon", "2026-03-19T12:00:00-04:00"),
    ("tomorrow at midnight", "2026-03-20T00:00:00-04:00"),
    ("tomorrow at 8 in the evening", "2026-03-19T20:00:00-04:00"),
])
def test_explicit_zone_composition(expression, expected, zone):
    assert parse_time(f"{expression} {zone}", NOW.astimezone(UTC)) == expected


@pytest.mark.parametrize("day, date", [
    ("tomorrow", "2026-03-19"),
    ("next friday", "2026-03-20"),
])
@pytest.mark.parametrize("part, hour", [
    ("morning", "08"),
    ("afternoon", "20"),
    ("evening", "20"),
])
@pytest.mark.parametrize("zone", [None, "ET"])
def test_day_before_leading_daypart_and_clock(day, date, part, hour, zone):
    expression = f"{day} in the {part} at 8"
    if zone:
        expression += f" {zone}"
    expected = f"{date}T{hour}:00:00-04:00"
    now = NOW.astimezone(UTC) if zone else NOW
    assert parse_time(expression, now) == expected


@pytest.mark.parametrize("expression", [
    "8am tonight", "8 A.M. this evening", "20:00 in the morning",
    "tomorrow at 8am in the evening", "8pm this morning", "0:00 tonight",
    "8 this morning in the evening", "noon in the morning", "13:00 this morning",
    "tomorrow in the morning at 8pm", "next friday in the afternoon at 8am",
])
def test_contradictions_are_rejected(expression):
    with pytest.raises(ValueError, match="[Cc]ontradict"):
        parse_time(expression, NOW)


@pytest.mark.parametrize("expression", [
    "8:00 please", "8:00 tonight please", "8:00 at 9pm",
    "8:00 tonight tomorrow friday", "tomorrow at 8:00 tonight friday", "noon please",
    "8", "13 tonight", "24:00", "24:01", "8:60 tonight", "0am", "13pm",
    "8 in the evening in Mars Standard Time", "8 tonight CST", "noon PST",
    "8 tonight in NotAReal/Zone", "8 tonight XYZ",
])
def test_closed_grammar_and_zone_rejection(expression):
    with pytest.raises(ValueError):
        parse_time(expression, NOW)


def test_uppercase_named_clocks_are_not_zone_abbreviations():
    assert parse_time("at NOON", NOW) == "2026-03-18T12:00:00-04:00"
    assert parse_time("at MIDNIGHT", NOW) == "2026-03-19T00:00:00-04:00"


@pytest.mark.parametrize("tail", ["tonight", "in the morning", "this afternoon"])
def test_duration_tails_do_not_turn_duration_components_into_clocks(tail):
    assert parse_time(f"in 1 hour 30 minutes {tail}", NOW) == (
        "2026-03-18T11:30:00-04:00"
    )
    with pytest.raises(ValueError, match="Unknown time unit: fortnights"):
        parse_time(f"in 1 hour 30 fortnights {tail}", NOW)


def test_explicit_zone_uses_local_day_before_midnight_rollover():
    now = datetime(2026, 3, 18, 1, tzinfo=UTC)
    assert parse_time("midnight ET", now) == "2026-03-18T00:00:00-04:00"


@pytest.mark.parametrize("expression, now, expected", [
    ("midnight", datetime(2026, 3, 8, 0, 30, tzinfo=NY), "2026-03-09T00:00:00-04:00"),
    ("noon", datetime(2026, 3, 8, 0, 30, tzinfo=NY), "2026-03-08T12:00:00-04:00"),
    ("1:30 in the morning", datetime(2026, 11, 1, 1, 45, tzinfo=NY),
     "2026-11-01T01:30:00-05:00"),
    ("tomorrow at 2:30 in the morning", datetime(2026, 3, 7, 12, tzinfo=NY),
     "2026-03-08T03:30:00-04:00"),
])
def test_dst_rules_still_apply(expression, now, expected):
    assert parse_time(expression, now) == expected


# #855: outside strict mode the weekday fallback used to keep only the text after
# "at", so "Friday evening at 9:00" became 09:00. A day part right before the
# "at" is now read with the clock, in the form strict mode already uses.
@pytest.mark.parametrize("expression, expected", [
    ("friday evening at 9:00", "2026-03-20T21:00:00-04:00"),
    ("Friday evening at 9:00 ET", "2026-03-20T21:00:00-04:00"),
    ("friday evening at 9", "2026-03-20T21:00:00-04:00"),
    ("friday afternoon at 3", "2026-03-20T15:00:00-04:00"),
    ("friday this evening at 8", "2026-03-20T20:00:00-04:00"),
    ("friday morning at 7:30", "2026-03-20T07:30:00-04:00"),
    ("friday at 9:00", "2026-03-20T09:00:00-04:00"),
    ("friday at 9pm", "2026-03-20T21:00:00-04:00"),
])
def test_weekday_day_part_before_at_keeps_its_meaning(expression, expected):
    now = NOW.astimezone(UTC) if expression.endswith(" ET") else NOW
    assert parse_time(expression, now) == expected


def test_weekday_day_part_contradicting_the_clock_is_refused():
    with pytest.raises(ValueError, match="[Cc]ontradict"):
        parse_time("friday morning at 9pm", NOW)


# #886: these all became Friday 09:00, without a word.
@pytest.mark.parametrize("expression, expected", [
    ("friday night at 9:00", "2026-03-20T21:00:00-04:00"),
    ("next friday night at 11:30", "2026-03-20T23:30:00-04:00"),
    ("friday night at 9", "2026-03-20T21:00:00-04:00"),
    ("Friday night at 9:00 ET", "2026-03-20T21:00:00-04:00"),
    ("Friday night at 9:00 UTC+2", "2026-03-20T21:00:00+02:00"),
    # A clock that says which half of the day it is means what it always did.
    ("friday night at 9pm", "2026-03-20T21:00:00-04:00"),
    ("friday night at 21:00", "2026-03-20T21:00:00-04:00"),
    ("friday night at midnight", "2026-03-21T00:00:00-04:00"),
    ("friday night at 1am", "2026-03-20T01:00:00-04:00"),
    ("friday night at 5:30 in the evening", "2026-03-20T17:30:00-04:00"),
])
def test_weekday_night_before_at(expression, expected):
    now = NOW.astimezone(UTC) if expression.endswith(" ET") else NOW
    assert parse_time(expression, now) == expected


@pytest.mark.parametrize("expression", [
    "friday evening", "friday night", "next friday night", "friday afternoon", "friday tonight",
    "friday in the evening", "friday this evening", "friday, late evening",
    "friday evening to call mom", "friday evening 8:00", "friday evening 8pm",
    "friday night at 12:30", "friday night at 2",
    "friday after 5pm", "next friday before 17:00", "friday after 5", "friday before noon",
    "friday around 5pm", "friday between 5 and 6pm", "friday after 5 to call mom",
    "friday morning 8:00", "friday morning 8", "friday early, before 7am", "friday - 5pm",
    "friday no later than 5pm", "friday sometime after 3", "friday from 9 to 5",
    "friday between 5-6pm", "friday after 5 - call mom", "friday by 10.",
    "next friday, 5 p.m.", "friday - 21:00", "friday - midnight",
    "friday before 5, then leave", "friday after 5 or 6", "friday by 9 o'clock",
    "friday around 5 in the evening", "friday by 5 please",
    "friday after 5 this evening to call mom",
    "friday around 9 o'clock in the evening", "friday after 9 o'clock please",
    "friday around 9 o’clock this evening please", "friday after 5 please tonight",
    "friday around 5ish", "friday after 5ish", "friday around 5-ish",
    "friday after 5-ish please in the evening", "friday by 5ish to call mom",
])
def test_a_weekday_time_that_cannot_be_used_is_refused(expression):
    with pytest.raises(ValueError, match="Cannot parse time"):
        parse_time(expression, NOW)


@pytest.mark.parametrize("expression", [
    "friday", "next friday", "fri", "friday morning", "friday in the morning",
    "friday to call mom", "friday please", "friday about the 3 servers", "friday after lunch",
    "friday to plan the night shift",
    # Numbers and clocks in the reminder's own text are not its time.
    "friday to collect logs from 3 hosts", "friday to review the noon report",
    "friday to check the 5pm backup", "friday about 3 servers", "friday morning, 8 people come",
    "friday until 2 builds are done", "friday - restart the 21:00 job",
    "friday about 5% growth", "friday about #5", "friday after 3-4 people answer",
    "friday about 4.40", "friday before 8080 is free",
    # Punctuation alone does not turn a bare hour into a time. Even with a
    # time word, require the whole numeric token and a clearly temporal tail.
    "friday - 90-day review", "friday - 1 on 1 with Sam", "friday - 5",
    "friday about 15-minute backups", "friday about 2-factor authentication",
    "friday about 2,000 failed logins", "friday about 5 to 10 servers",
    "friday about 24/7 support", "friday after 5 or more people reply",
    "friday about 5 for 10 tickets", "friday about 5 on 5 practice",
    "friday about 5 – 10 servers", "friday about 5, 6 and 7 people",
    "friday about 5, then 6 people",
    "friday about 5.5 hours", "friday about 5:30ish backups",
    "friday about 5ish servers", "friday after 5-ish people reply", "friday about 50ish",
])
def test_a_weekday_without_another_time_is_nine_in_the_morning(expression):
    assert parse_time(expression, NOW) == "2026-03-20T09:00:00-04:00"


# A lowercase city before "time" names a zone just as its capitalized form does:
# both are refused instead of the lowercase one being dropped as prose (#855).
@pytest.mark.parametrize("expression", [
    "tomorrow at 9am tokyo time", "tomorrow at 9am Tokyo time", "friday at 9am paris time",
])
def test_lowercase_city_time_is_refused_like_the_capitalized_form(expression):
    with pytest.raises(ValueError, match="Unrecognized timezone"):
        parse_time(expression, NOW)


@pytest.mark.parametrize("expression, expected", [
    ("tomorrow at 9am lunch time", "2026-03-19T09:00:00-04:00"),
    ("tomorrow at 9am local time", "2026-03-19T09:00:00-04:00"),
    ("in 2 hours time", "2026-03-18T12:00:00-04:00"),
])
def test_non_zone_time_tails_are_unchanged(expression, expected):
    assert parse_time(expression, NOW) == expected
