from __future__ import annotations

from datetime import timedelta
from zoneinfo import ZoneInfo

import pytest

from app.rates import METERS_PER_MILE
from app.ui import ManualTripValidationError, parse_manual_trip_input
from app.ui.manual import manual_trip_ends_next_day, parse_manual_trip_times


TZ = ZoneInfo("America/Los_Angeles")


def test_manual_input_uses_display_timezone_and_converts_distance():
    started, ended, distance_m = parse_manual_trip_input(
        "2026-07-14", "09:15", "10:45", "12.5", TZ
    )

    assert started.tzinfo == TZ
    assert started.hour == 9 and ended.hour == 10
    assert distance_m == pytest.approx(12.5 * METERS_PER_MILE)


def test_manual_input_treats_non_later_end_as_overnight():
    started, ended, _ = parse_manual_trip_input(
        "2026-07-14", "23:30", "01:00", "1", TZ
    )

    assert ended - started == timedelta(hours=1, minutes=30)
    assert ended.date().isoformat() == "2026-07-15"


@pytest.mark.parametrize("date_value,start,end", [
    ("bad", "09:00", "10:00"),
    ("2026-07-14", "bad", "10:00"),
    ("2026-07-14", "09:00", "bad"),
])
def test_manual_input_rejects_invalid_dates_and_times(date_value, start, end):
    with pytest.raises(ManualTripValidationError) as exc:
        parse_manual_trip_input(date_value, start, end, "1", TZ)
    assert exc.value.errors


@pytest.mark.parametrize(
    "distance", ["nan", "inf", "-inf", "0", "-1", "1e308", "not-a-number"]
)
def test_manual_input_rejects_non_finite_or_non_positive_distance(distance):
    with pytest.raises(ManualTripValidationError) as exc:
        parse_manual_trip_input("2026-07-14", "09:00", "10:00", distance, TZ)
    assert "distance" in exc.value.errors


@pytest.mark.parametrize(("distance", "fields"), [
    # A bad distance is reported alone, which the create route turns into
    # "Invalid distance" rather than "Invalid date/time".
    ("", {"distance"}), ("0", {"distance"}), ("1", {"end_time"}),
])
def test_manual_input_refuses_an_overnight_end_past_the_last_date(distance, fields):
    with pytest.raises(ManualTripValidationError) as exc:
        parse_manual_trip_input("9999-12-31", "23:00", "01:00", distance, ZoneInfo("UTC"))
    assert set(exc.value.errors) == fields


def test_manual_times_refuse_an_overnight_end_past_the_last_date():
    with pytest.raises(ManualTripValidationError) as exc:
        parse_manual_trip_times("9999-12-31", "23:00", "01:00", ZoneInfo("UTC"))
    assert set(exc.value.errors) == {"end_time"}


def test_manual_input_rejects_spring_forward_gap_start_time():
    # Clocks in America/Los_Angeles jump from 02:00 to 03:00 on 2026-03-08,
    # so 02:30 never occurs and must not be silently reinterpreted.
    with pytest.raises(ManualTripValidationError) as exc:
        parse_manual_trip_input("2026-03-08", "02:30", "04:00", "1", TZ)
    assert "start_time" in exc.value.errors


def test_manual_input_rejects_spring_forward_gap_end_time():
    with pytest.raises(ManualTripValidationError) as exc:
        parse_manual_trip_input("2026-03-08", "01:00", "02:30", "1", TZ)
    assert "end_time" in exc.value.errors


def test_manual_input_accepts_fall_back_ambiguous_time():
    # 01:30 occurs twice on 2026-11-01 when America/Los_Angeles falls back;
    # this must still be accepted and resolve to the first (fold=0) instant.
    started, ended, _ = parse_manual_trip_input(
        "2026-11-01", "01:30", "02:00", "1", TZ
    )

    assert started.fold == 0
    assert started.hour == 1 and started.minute == 30
    assert ended - started == timedelta(minutes=30)


@pytest.mark.parametrize(("start", "end"), [
    ("09:00", "08:59"), ("09:00", "09:00"), ("09:00", "09:00:00"),
    ("09:00", "09:00:00.5"), ("09:00:00.5", "09:00:00.25"), ("09:00:00.5", "09:00:00.5"),
    ("09:00:00.1234567", "09:00:00.1234561"), ("23:30", "00:15"), ("09:00", "09:30"),
])
def test_next_day_note_rule_matches_what_the_parser_stores(start, end):
    started_at, ended_at, _ = parse_manual_trip_input("2026-07-14", start, end, "1", TZ)
    assert manual_trip_ends_next_day(start, end) == (ended_at.date() > started_at.date())


@pytest.mark.parametrize(("start", "end"), [("", "09:00"), ("09:00", ""), ("9:00", "08:00"), ("09:00", "24:00")])
def test_next_day_note_rule_is_false_for_times_the_parser_refuses(start, end):
    assert manual_trip_ends_next_day(start, end) is False
