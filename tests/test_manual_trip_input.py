from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from fastapi import HTTPException

from app.rates import METERS_PER_MILE
from app.ui import ManualTripValidationError, make_router, parse_manual_trip_input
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


LONDON, TOKYO = ZoneInfo("Europe/London"), ZoneInfo("Asia/Tokyo")
OUT_OF_RANGE = "That date is out of range."
CLOCK_CHANGE = (
    "That time does not exist on this date (clocks skip forward for daylight saving). "
    "Enter a later time."
)


def _create_error(date_value, start, end, tz):
    with pytest.raises(ManualTripValidationError) as exc:
        parse_manual_trip_input(date_value, start, end, "1", tz)
    return exc.value.errors


def _edit_error(date_value, start, end, tz):
    with pytest.raises(ManualTripValidationError) as exc:
        parse_manual_trip_times(date_value, start, end, tz)
    return exc.value.errors


OUT_OF_RANGE_CASES = [
    pytest.param("9999-12-31", "22:00", "23:00", TZ, {"date"}, id="last-start"),
    pytest.param("9999-12-31", "09:00", "22:00", TZ, {"end_time"}, id="last-end"),
    pytest.param("9999-12-30", "23:00", "22:00", TZ, {"end_time"}, id="last-end-overnight"),
    pytest.param("9999-12-31", "09:00", "08:00", TZ, {"end_time"}, id="day-after-last-behind"),
    pytest.param("9999-12-31", "23:00", "01:00", TOKYO, {"end_time"}, id="day-after-last-ahead"),
    pytest.param("0001-01-01", "01:00", "12:00", TOKYO, {"date"}, id="first-start"),
]


@pytest.mark.parametrize(("date_value", "start", "end", "tz", "fields"), OUT_OF_RANGE_CASES)
@pytest.mark.parametrize("error", [_create_error, _edit_error], ids=["create", "edit"])
def test_manual_times_outside_the_calendar_are_field_errors(error, date_value, start, end, tz, fields):
    assert error(date_value, start, end, tz) == dict.fromkeys(fields, OUT_OF_RANGE)


@pytest.mark.parametrize(("date_value", "start", "end", "tz", "_fields"), OUT_OF_RANGE_CASES)
def test_create_answers_a_time_outside_the_calendar_with_a_400(date_value, start, end, tz, _fields):
    create = next(route.endpoint for route in make_router().routes
                  if route.path == "/trips/manual" and "POST" in route.methods)
    request = SimpleNamespace(state=SimpleNamespace(config=SimpleNamespace(display_tz=tz)))
    with pytest.raises(HTTPException) as exc:
        asyncio.run(create(request, date_value, start, end, "1", route_mode="none"))
    assert (exc.value.status_code, exc.value.detail) == (400, "Invalid date/time")


@pytest.mark.parametrize(("date_value", "start", "end", "tz"), [
    ("9999-12-31", "09:00", "15:59", TZ),
    ("9999-12-31", "09:00", "23:59", TOKYO),
    ("9999-12-30", "23:00", "15:00", TZ),
    ("0001-01-01", "00:00", "12:00", TZ),
    ("0001-01-01", "12:00", "13:00", TOKYO),
])
def test_manual_times_at_the_ends_of_the_calendar_are_accepted(date_value, start, end, tz):
    started, ended = parse_manual_trip_times(date_value, start, end, tz)
    assert started.strftime("%H:%M") == start and ended.strftime("%H:%M") == end
    assert started < ended


@pytest.mark.parametrize("error", [_create_error, _edit_error], ids=["create", "edit"])
@pytest.mark.parametrize(("date_value", "start", "end", "tz", "fields"), [
    ("2026-03-08", "02:30", "04:00", TZ, {"start_time"}),
    ("2026-03-08", "01:00", "02:30", TZ, {"end_time"}),
    ("2026-03-08", "02:15", "02:45", TZ, {"start_time", "end_time"}),
    # The end is on the next day, and only there is it skipped.
    ("2026-03-07", "23:00", "02:30", TZ, {"end_time"}),
    ("2026-03-28", "23:00", "01:30", LONDON, {"end_time"}),
])
def test_manual_times_skipped_by_a_clock_change_are_refused(error, date_value, start, end, tz, fields):
    assert error(date_value, start, end, tz) == dict.fromkeys(fields, CLOCK_CHANGE)


def test_an_overnight_end_is_read_on_the_next_day_after_a_clock_change():
    started, ended = parse_manual_trip_times("2026-03-08", "23:00", "02:30", TZ)
    assert (started, ended) == (
        datetime(2026, 3, 8, 23, tzinfo=TZ), datetime(2026, 3, 9, 2, 30, tzinfo=TZ),
    )


@pytest.mark.parametrize(("start", "end"), [("09:00Z", "10:00"), ("09:00", "10:00+02:00"), ("09:00Z", "10:00Z")])
def test_manual_times_with_an_offset_are_refused(start, end):
    with pytest.raises(ManualTripValidationError):
        parse_manual_trip_times("2026-07-14", start, end, TZ)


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
