"""Coverage for src/tools/time_parser.py (RFC-006 P6).

Pure-logic natural-language time parsing. Every test injects an explicit ``now``
(a fixed Wednesday noon UTC) so results are fully deterministic — no wall clock.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from src.tools import time_parser
from src.tools.time_parser import (
    _next_weekday,
    _split_time_of_day,
    parse_time,
    set_default_timezone,
)

# 2026-03-18 is a Wednesday.
NOW = datetime(2026, 3, 18, 12, 0, tzinfo=ZoneInfo("UTC"))


class TestParseTimeOfDay:
    def test_12_hour(self):
        assert _split_time_of_day("9am")[0] == (9, 0)
        assert _split_time_of_day("9:30pm")[0] == (21, 30)
        assert _split_time_of_day("12am")[0] == (0, 0)   # midnight
        assert _split_time_of_day("12pm")[0] == (12, 0)  # noon

    def test_24_hour(self):
        assert _split_time_of_day("17:00")[0] == (17, 0)
        assert _split_time_of_day("09:30")[0] == (9, 30)

    def test_bare_hour_is_none(self):
        assert _split_time_of_day("9") is None


class TestNextWeekday:
    def test_wraps_to_next_week(self):
        # NOW is Wednesday (2). Next Wednesday is +7 days.
        assert _next_weekday(NOW, 2).day == 25
        # Next Friday (4) is +2 days.
        assert _next_weekday(NOW, 4).day == 20


class TestRelative:
    def test_in_units(self):
        assert parse_time("in 30 minutes", NOW).startswith("2026-03-18T12:30")
        assert parse_time("in 2 hours", NOW).startswith("2026-03-18T14:00")
        assert parse_time("in 1 day", NOW).startswith("2026-03-19T12:00")

    def test_in_unknown_unit(self):
        with pytest.raises(ValueError, match="Unknown time unit"):
            parse_time("in 5 fortnights", NOW)


class TestTomorrowToday:
    def test_tomorrow_default_and_timed(self):
        assert parse_time("tomorrow", NOW).startswith("2026-03-19T09:00")
        assert parse_time("tomorrow at 3pm", NOW).startswith("2026-03-19T15:00")

    def test_tomorrow_bad_time(self):
        with pytest.raises(ValueError, match="Cannot parse time"):
            parse_time("tomorrow at bogus", NOW)

    def test_today_timed_and_requires_time(self):
        assert parse_time("today at 5pm", NOW).startswith("2026-03-18T17:00")
        with pytest.raises(ValueError, match="requires a time"):
            parse_time("today", NOW)

    def test_today_bad_time(self):
        with pytest.raises(ValueError, match="Cannot parse time"):
            parse_time("today at nope", NOW)


class TestWeekdays:
    def test_next_dayname(self):
        assert parse_time("next Monday", NOW).startswith("2026-03-23T09:00")
        assert parse_time("next Monday at 3pm", NOW).startswith("2026-03-23T15:00")

    def test_next_dayname_bad_time(self):
        with pytest.raises(ValueError, match="Cannot parse time"):
            parse_time("next Monday at zzz", NOW)

    def test_bare_dayname(self):
        assert parse_time("friday", NOW).startswith("2026-03-20T09:00")
        assert parse_time("friday at 10am", NOW).startswith("2026-03-20T10:00")

    def test_bare_dayname_bad_time(self):
        with pytest.raises(ValueError, match="Cannot parse time"):
            parse_time("friday at ???", NOW)


class TestAtAndBareTime:
    def test_at_future_today(self):
        assert parse_time("at 5pm", NOW).startswith("2026-03-18T17:00")

    def test_at_past_rolls_to_tomorrow(self):
        # 9am is before NOW (noon) → tomorrow
        assert parse_time("at 9am", NOW).startswith("2026-03-19T09:00")

    def test_at_bad_time(self):
        with pytest.raises(ValueError, match="Cannot parse time"):
            parse_time("at half-past-something", NOW)

    def test_bare_time_future_and_past(self):
        assert parse_time("5pm", NOW).startswith("2026-03-18T17:00")
        assert parse_time("9am", NOW).startswith("2026-03-19T09:00")  # past → tomorrow

    def test_unparseable(self):
        with pytest.raises(ValueError, match="Cannot parse time expression"):
            parse_time("sometime next century", NOW)


class TestDefaults:
    def test_now_none_uses_wall_clock(self):
        # No now → uses the module default tz; just assert it produces ISO output.
        out = parse_time("in 1 hour")
        assert "T" in out and out.count(":") >= 2

    def test_naive_now_gets_tz(self):
        naive = datetime(2026, 3, 18, 12, 0)  # no tzinfo
        assert parse_time("in 1 hour", naive).startswith("2026-03-18T13:00")

    def test_set_default_timezone(self):
        try:
            set_default_timezone("America/New_York")
            assert time_parser._default_tz.key == "America/New_York"
        finally:
            set_default_timezone("UTC")  # restore


NY = ZoneInfo("America/New_York")


def _elapsed(expression: str, now: datetime) -> timedelta:
    result = datetime.fromisoformat(parse_time(expression, now))
    return result.astimezone(UTC) - now.astimezone(UTC)


class TestCompoundDurations:
    @pytest.mark.parametrize("expression", [
        "in 1 hour 30 minutes", "in 1 hour and 30 minutes", "in 1 hour, 30 minutes"
    ])
    def test_compound_hours_and_minutes(self, expression):
        assert parse_time(expression, NOW).startswith("2026-03-18T13:30")

    def test_days_weeks_and_elapsed_units(self):
        assert parse_time("in 2 days 3 hours", NOW).startswith("2026-03-20T15:00")
        assert parse_time("in 1 week 2 days", NOW).startswith("2026-03-27T12:00")

    @pytest.mark.parametrize("expression", ["in 2 days at 9am", "in 2 days 9am"])
    def test_days_then_clock(self, expression):
        assert parse_time(expression, NOW).startswith("2026-03-20T09:00")

    def test_unknown_later_unit(self):
        with pytest.raises(ValueError, match="Unknown time unit: fortnights"):
            parse_time("in 1 hour 30 fortnights", NOW)

    @pytest.mark.parametrize("expression", [
        "in 1 hour 30m", "in 1 hour and a half", "in 2 hours tomorrow",
        "in 2 hours at 5pm", "in 2 days on friday", "in 0 hours at 5pm",
    ])
    def test_rejects_unconsumed_time_words(self, expression):
        with pytest.raises(ValueError, match="Cannot parse time expression"):
            parse_time(expression, NOW)

    @pytest.mark.parametrize("tail", [
        " please", " from now", " or so", " at the latest", " to check the 3 servers",
        " tonight", " today",
    ])
    def test_harmless_tails(self, tail):
        assert parse_time("in 2 hours" + tail, NOW) == parse_time("in 2 hours", NOW)
        assert parse_time("at 5pm" + tail, NOW) == parse_time("at 5pm", NOW)


class TestClockTimeWithDay:
    @pytest.mark.parametrize("expression", ["at 5pm tomorrow", "5pm tomorrow"])
    def test_tomorrow_after_time(self, expression):
        assert parse_time(expression, NOW).startswith("2026-03-19T17:00")

    @pytest.mark.parametrize("expression, expected", [
        ("at 9am on monday", "2026-03-23T09:00"),
        ("3pm friday", "2026-03-20T15:00"),
        ("friday 3pm", "2026-03-20T15:00"),
        ("next friday 3pm", "2026-03-20T15:00"),
        ("sat at 3pm", "2026-03-21T15:00"),
    ])
    def test_day_and_time_orders(self, expression, expected):
        assert parse_time(expression, NOW).startswith(expected)


class TestDaylightSaving:
    def test_elapsed_hours_across_spring_forward(self):
        assert _elapsed("in 24 hours", datetime(2026, 3, 7, 12, tzinfo=NY)) == timedelta(hours=24)
        assert _elapsed("in 2 hours", datetime(2026, 3, 8, 1, 30, tzinfo=NY)) == timedelta(hours=2)

    def test_elapsed_hours_across_fall_back(self):
        now = datetime(2026, 11, 1, 1, 30, tzinfo=NY)
        assert parse_time("in 1 hour", now) == "2026-11-01T01:30:00-05:00"
        assert _elapsed("in 24 hours", datetime(2026, 10, 31, 12, tzinfo=NY)) == timedelta(hours=24)

    def test_days_keep_wall_clock(self):
        now = datetime(2026, 3, 7, 12, tzinfo=NY)
        assert parse_time("in 1 day", now) == "2026-03-08T12:00:00-04:00"
        assert parse_time("tomorrow at 9am", now) == "2026-03-08T09:00:00-04:00"

    def test_skipped_and_repeated_clock_times(self):
        assert parse_time("tomorrow at 2:30am", datetime(2026, 3, 7, 12, tzinfo=NY)) == (
            "2026-03-08T03:30:00-04:00"
        )
        assert parse_time("tomorrow at 1:30am", datetime(2026, 10, 31, 12, tzinfo=NY)) == (
            "2026-11-01T01:30:00-04:00"
        )

    def test_configured_zone_when_now_omitted(self, monkeypatch):
        class FixedClock(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime(2026, 3, 8, 6, 30, tzinfo=UTC).astimezone(tz)

        monkeypatch.setattr(time_parser, "_default_tz", NY)
        monkeypatch.setattr(time_parser, "datetime", FixedClock)
        result = datetime.fromisoformat(parse_time("in 2 hours"))
        assert result.astimezone(UTC) == datetime(2026, 3, 8, 8, 30, tzinfo=UTC)


class TestExplicitTimezone:
    @pytest.mark.parametrize("suffix, expected", [
        ("UTC+02:00", "2026-03-19T09:00:00+02:00"),
        ("in UTC-03:30", "2026-03-18T09:00:00-03:30"),
        ("utc-00:30", "2026-03-19T09:00:00-00:30"),
        ("UTC+2", "2026-03-19T09:00:00+02:00"),
        ("UTC+02", "2026-03-19T09:00:00+02:00"),
        ("UTC+0530", "2026-03-19T09:00:00+05:30"),
        ("UTC+5:30", "2026-03-19T09:00:00+05:30"),
        ("UTC +02:00", "2026-03-19T09:00:00+02:00"),
        ("GMT+02:00", "2026-03-19T09:00:00+02:00"),
        ("GMT-3", "2026-03-18T09:00:00-03:00"),
        ("+02:00", "2026-03-19T09:00:00+02:00"),
    ])
    def test_fixed_offset_resolves_tomorrow_in_requested_zone(self, suffix, expected):
        now = datetime(2026, 3, 18, 1, tzinfo=UTC)
        assert parse_time(f"tomorrow at 9am {suffix}", now) == expected

    @pytest.mark.parametrize("suffix", [
        "Pacific Time", "pacific time", "Mars Standard Time", "London time", "Pacific",
        "Australian Eastern Time", "Australian Eastern", "UTC+24:00", "UTC-03:60",
        "UTC+530", "UTC+", "PST time",
    ])
    def test_rejects_unsupported_zone_suffix(self, suffix):
        with pytest.raises(ValueError, match="timezone|Timezone"):
            parse_time(f"tomorrow at 9am {suffix}", NOW)

    @pytest.mark.parametrize("expression", [
        "tomorrow at 9am in Pacific Time UTC+02:00", "tomorrow at 9am Pacific GMT+1",
    ])
    def test_an_unsupported_zone_before_a_supported_one_is_rejected(self, expression):
        with pytest.raises(ValueError, match="Unrecognized timezone 'Pacific"):
            parse_time(expression, NOW)

    def test_a_misspelled_iana_zone_before_an_offset_is_rejected(self):
        with pytest.raises(ValueError, match="Unknown timezone: Europe/Londen"):
            parse_time("tomorrow at 9am in Europe/Londen UTC+2", NOW)

    def test_in_before_an_offset_ignores_case(self):
        now = datetime(2026, 3, 18, 1, tzinfo=UTC)
        assert parse_time("tomorrow at noon In +02:00", now) == "2026-03-19T12:00:00+02:00"

    def test_in_before_a_zone_alias_with_time(self):
        now = datetime(2026, 3, 18, 1, tzinfo=UTC)
        assert parse_time("tomorrow at noon in ET time", now) == "2026-03-18T12:00:00-04:00"

    @pytest.mark.parametrize("expression", [
        "tomorrow at 9am in CEST UTC-5", "tomorrow at 9am in UTC and UTC-5",
        "tomorrow at 9am CEST UTC-5", "tomorrow at 9am in Mars UTC+2",
        "tomorrow in the morning at 9am in Asia/Tokyo and UTC-5",
        "tomorrow in the morning at 9am in Tokyo UTC-5",
        "tomorrow in the morning at 9am Tokyo UTC-5",
        "tomorrow at 9am PT in UTC-5", "tomorrow at 9am CT in UTC-5",
        "tomorrow at 9am MSK in UTC-5", "9am Europe/Berlin tomorrow UTC+2",
        "tomorrow UTC 9am +02:00", "tomorrow at 9am Eastern Time, in UTC-5",
        "tomorrow at 9am +02:00, in UTC-5", "9am Eastern Time tomorrow in UTC-5",
        "9am +02:00 tomorrow in UTC-5", "in the morning at 9am Tokyo in UTC-5",
        "tomorrow at 9am in UTC and ET time", "tomorrow at 9am in ET and UTC time",
        "tomorrow at 9am in Asia/Tokyo and ET time", "tomorrow at 9am+02:00 in UTC-5",
        "tomorrow at 9am - 02:00 in UTC-5", "tomorrow at 9am 東京 in UTC-5",
        "tomorrow at 9am Москва in UTC-5", "Friday in UTC at 9am UTC-5",
        "next Friday in Asia/Tokyo at 9am UTC-5", "Friday +02:00 at 9am in UTC-5",
        "Friday in UTC at 9am ET time", "at 9am\nin UTC and UTC-5",
        "next Friday at 9am\nin Asia/Tokyo and UTC-5",
    ])
    def test_an_unsupported_zone_before_an_offset_is_refused(self, expression):
        # Final review of PR #850: the offset must not hide the zone in front of it.
        with pytest.raises(ValueError, match="timezone|Timezone|Cannot parse"):
            parse_time(expression, NOW)

    @pytest.mark.parametrize("expression,expected", [
        ("in 2 HOURS UTC", "2026-03-18T14:00:00+00:00"),
        ("in 10 MIN UTC", "2026-03-18T12:10:00+00:00"),
        ("in 2 DAYS ET", "2026-03-20T08:00:00-04:00"),
        ("next friday in the afternoon at 3:30 pm UTC+1", "2026-03-20T15:30:00+01:00"),
        ("at 9 in the morning tomorrow UTC+2", "2026-03-19T09:00:00+02:00"),
        ("tomorrow in the morning at 9 a.m. UTC", "2026-03-19T09:00:00+00:00"),
        ("next friday in the afternoon at 3:30 p.m. America/New_York",
         "2026-03-20T15:30:00-04:00"),
        ("tomorrow in the afternoon at noon ET", "2026-03-19T12:00:00-04:00"),
        ("TOMORROW AT 9AM UTC+2", "2026-03-19T09:00:00+02:00"),
        ("NEXT FRI AT 9 AM UTC", "2026-03-20T09:00:00+00:00"),
        ("IN 2 HOURS TIME UTC", "2026-03-18T14:00:00+00:00"),
        ("IN 1 DAY AT THE SAME TIME ET", "2026-03-19T08:00:00-04:00"),
        ("IN 2 HOURS FROM NOW ET", "2026-03-18T10:00:00-04:00"),
        ("9am in the morning, tomorrow UTC", "2026-03-19T09:00:00+00:00"),
        ("9am in the morning, on Friday UTC", "2026-03-20T09:00:00+00:00"),
        ("at 3pm in the afternoon, tomorrow ET", "2026-03-19T15:00:00-04:00"),
        ("IN 2 HOURS TIME UTC+2", "2026-03-18T16:00:00+02:00"),
        ("9am in the morning, tomorrow UTC+2", "2026-03-19T09:00:00+02:00"),
        ("tomorrow at 3 p.m. UTC-5", "2026-03-19T15:00:00-05:00"),
        ("next friday in the afternoon at 3:30 p.m. UTC+2", "2026-03-20T15:30:00+02:00"),
        ("in 1 day at 3 p.m. GMT+5", "2026-03-19T15:00:00+05:00"),
        ("in 1 day at the same time UTC+2", "2026-03-19T14:00:00+02:00"),
        ("in 2 hours from now GMT-3", "2026-03-18T11:00:00-03:00"),
        ("tomorrow at 9am ET time", "2026-03-19T09:00:00-04:00"),
        ("at 9am\non Friday in UTC-5", "2026-03-20T09:00:00-05:00"),
        ("Friday evening at 9pm UTC+2", "2026-03-20T21:00:00+02:00"),
        ("Friday in the morning at 9 UTC+2", "2026-03-20T09:00:00+02:00"),
        ("Friday evening at 9:00 in UTC+2", "2026-03-20T21:00:00+02:00"),
        ("next Friday afternoon at 3:30 in UTC-5", "2026-03-20T15:30:00-05:00"),
        ("next Friday, in the afternoon at 3:30 in ET time", "2026-03-20T15:30:00-04:00"),
    ])
    def test_units_and_day_parts_before_a_zone_are_not_zones(self, expression, expected):
        # Re-review of PR #850: capitalized units and a lone day part are not a zone.
        assert parse_time(expression, NOW) == expected

    def test_a_day_part_contradicting_its_clock_before_an_offset_is_refused(self):
        # Sixth re-review of PR #850: the day part is read with the clock, not dropped.
        with pytest.raises(ValueError, match="contradicts"):
            parse_time("Friday evening at 9am in UTC+2", NOW)

    def test_rejection_names_the_zone_it_did_not_recognize(self):
        with pytest.raises(ValueError, match="'Central European Summer Time'"):
            parse_time("tomorrow at 9am Central European Summer Time", NOW)

    @pytest.mark.parametrize("expression", [
        "tomorrow at 9am EST UTC+02:00", "tomorrow at 9am Europe/Berlin +01:00",
        "tomorrow at 9am in UTC+2 ET time", "tomorrow at 9am UTC+2 ET",
        "tomorrow at 9am EST America/New_York", "tomorrow at 9am PST UTC+02:00",
        "tomorrow at 9am UTC+2 in ET time", "tomorrow at 9am ET in +02:00",
        "tomorrow at 9am ET IN +02:00", "tomorrow at 9am Eastern UTC+2",
        "tomorrow at 9am UTC UTC-5",
    ])
    def test_two_explicit_zones_are_rejected(self, expression):
        with pytest.raises(ValueError, match="Conflicting timezones"):
            parse_time(expression, NOW)

    @pytest.mark.parametrize("expression, expected", [
        ("9am FRI UTC+02:00", "2026-03-20T09:00:00+02:00"),
        ("in 2 days in the morning at 8 UTC+02:00", "2026-03-20T08:00:00+02:00"),
    ])
    def test_day_and_daypart_words_before_an_offset_are_not_zones(self, expression, expected):
        now = datetime(2026, 3, 18, 1, tzinfo=UTC)
        assert parse_time(expression, now) == expected

    @pytest.mark.parametrize("expression, same_as", [
        ("in 2 days at this exact time", "in 2 days"),
        ("in 2 hours time", "in 2 hours"),
        ("in 10 minutes time", "in 10 minutes"),
        ("in 3 days time", "in 3 days"),
        ("in 1 day at the same time", "in 1 day"),
        ("tomorrow at 9am on time", "tomorrow at 9am"),
        ("tomorrow at 9am local time", "tomorrow at 9am"),
        ("tomorrow at 9am UTC time", "tomorrow at 9am UTC"),
        ("tomorrow at 9am EST time", "tomorrow at 9am EST"),
    ])
    def test_time_word_that_names_no_new_zone_keeps_its_meaning(self, expression, same_as):
        assert parse_time(expression, NOW) == parse_time(same_as, NOW)

    @pytest.mark.parametrize("expression", [
        "tomorrow at 9am eastern time", "tomorrow at 9am Eastern", "tomorrow at noon Eastern Time",
    ])
    def test_eastern_on_its_own_still_means_new_york(self, expression):
        assert parse_time(expression, NOW).endswith("-04:00")

    @pytest.mark.parametrize("expression", [
        "tomorrow at 9am in America/New_York",
        "tomorrow at 9am EST",
        "tomorrow at 9am ET",
        "tomorrow at 9am New York time",
    ])
    def test_explicit_new_york_zone_overrides_default_and_obeys_dst(self, expression):
        now = datetime(2026, 3, 18, 12, tzinfo=UTC)
        assert parse_time(expression, now) == "2026-03-19T09:00:00-04:00"

    def test_explicit_zone_converts_now_before_resolving_relative_dates(self):
        # 01:00 UTC on Wednesday is still Tuesday evening in New York.
        now = datetime(2026, 3, 18, 1, tzinfo=UTC)
        assert parse_time("tomorrow at 9am America/New_York", now) == (
            "2026-03-18T09:00:00-04:00"
        )

    @pytest.mark.parametrize("expression", [
        "tomorrow at 9am in NotAReal/Zone",
        "tomorrow at 9am in Mars Standard Time",
        "tomorrow at 9am CST",
        "tomorrow at 9am in CST",
        "tomorrow at 9am PST",
    ])
    def test_rejects_unknown_or_ambiguous_explicit_zone(self, expression):
        with pytest.raises(ValueError, match="timezone|Timezone"):
            parse_time(expression, NOW)

    def test_utc_alias_is_explicit(self):
        assert parse_time("tomorrow at 9am UTC", NOW) == "2026-03-19T09:00:00+00:00"

    @pytest.mark.parametrize("expression, expected", [
        ("tomorrow at 9 in the morning", "2026-03-19T09:00:00+00:00"),
        ("tomorrow at 3 in the afternoon", "2026-03-19T15:00:00+00:00"),
        ("tomorrow at 7 in the evening", "2026-03-19T19:00:00+00:00"),
    ])
    def test_time_of_day_prose_is_a_clock_not_timezone(self, expression, expected):
        assert parse_time(expression, NOW) == expected
