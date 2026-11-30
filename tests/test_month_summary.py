"""The archive month summary's count and deduction note, without a database."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

import app.ui.trips as trips_ui
from app.main import make_templates
from app.rates import YearRate

pytestmark = pytest.mark.unit

TZ = ZoneInfo("UTC")
MI = 1609.344
RATES = {2026: YearRate(0.7)}


def _render(month: dict) -> str:
    config = SimpleNamespace(display_tz=TZ, app_version="test", missing_trip_gap_m=1000.0)
    return make_templates(config).env.get_template("_trip_month_summary.html").render(month=month)


def _month(**overrides) -> dict:
    return {
        "label": "January 2025", "year": 2025, "month_num": 1, "trip_count": 2,
        "total_m": 20 * MI, "business_m": 10 * MI, "business_deduction": None,
        "carried_rate": None, **overrides,
    }


def test_a_month_without_a_rate_says_the_deduction_is_unavailable():
    body = _render(_month())
    assert "deduction unavailable" in body
    assert "no mileage rate on file" in body
    assert '<a href="/settings">add one</a>' in body


def test_a_month_with_a_rate_shows_the_deduction_and_no_note():
    body = _render(_month(business_deduction=7.0))
    assert "$7.00 deduction" in body
    assert "unavailable" not in body


def test_a_month_before_any_rate_builds_with_no_deduction():
    row = {"trip_count": 1, "total_m": MI, "business_m": MI}
    assert trips_ui._build_month_summary(2025, 1, row, RATES)["business_deduction"] is None
    assert trips_ui._build_month_summary(2026, 1, row, RATES)["business_deduction"] == pytest.approx(0.7)


class _Cursor:
    def __init__(self, row):
        self.row = row

    async def execute(self, sql, params):
        pass

    async def fetchone(self):
        return self.row


def _fetch(monkeypatch, row):
    monkeypatch.setattr(trips_ui, "account_id", lambda conn: 1)
    conn = SimpleNamespace(cursor=lambda **kwargs: _Cursor(row))
    return asyncio.run(trips_ui._fetch_month_summary(
        conn, TZ, 2026, 1, RATES, "", None, None, None, "", "",
    ))


def test_a_month_of_only_not_my_vehicle_trips_still_has_a_summary_of_zero_trips(monkeypatch):
    summary = _fetch(monkeypatch, {"trip_count": 0, "row_count": 3, "total_m": 0, "business_m": 0})
    assert summary["trip_count"] == 0
    assert summary["total_m"] == 0.0
    assert "0 trips" in _render({**summary, "carried_rate": None})


def test_a_month_with_no_rows_has_no_summary(monkeypatch):
    assert _fetch(monkeypatch, {"trip_count": 0, "row_count": 0, "total_m": 0, "business_m": 0}) is None
    assert _fetch(monkeypatch, None) is None
