"""The rate form's guards that need no database: the high-rate notice and its
confirm form, the year range, and the bundle importer's year range."""
from __future__ import annotations

import asyncio
import functools
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from fastapi import HTTPException

from app.main import make_templates
from app.ui import make_router
from app.ui.settings import _high_rate_notices, _suggested_rate

pytestmark = pytest.mark.unit

ROW = {"year": 2026, "rate_per_mi": 0.725, "rate_h2_per_mi": None, "h2_start_month": None}


@functools.cache
def _upsert():
    for route in make_router().routes:
        if getattr(route, "path", None) == "/settings/rates" and "POST" in (route.methods or set()):
            return route.endpoint
    raise AssertionError("route POST /settings/rates missing")


def _render(**context) -> str:
    config = SimpleNamespace(display_tz=ZoneInfo("UTC"), app_version="test", missing_trip_gap_m=1000.0)
    template = make_templates(config).env.get_template("_rates_table.html")
    return template.render(rates=[ROW], **context)


@pytest.mark.parametrize("rate, suggestion", [(70, "0.70"), (72.5, "0.725"), (5.5, "0.055"), (700, "7.00")])
def test_suggestion_reads_the_rate_as_cents(rate, suggestion):
    assert _suggested_rate(rate) == suggestion


def test_only_a_rate_above_five_is_unusually_high():
    assert _high_rate_notices(5.0, None) == []
    assert _high_rate_notices(0.725, 0.75) == []
    assert _high_rate_notices(70.0, None) == [
        "$70.0000 per mile is unusually high. Did you mean 0.70?"
    ]
    assert _high_rate_notices(0.7, 70.0) == [
        "$70.0000 per mile (second half) is unusually high. Did you mean 0.70?"
    ]
    assert len(_high_rate_notices(70.0, 80.0)) == 2


def test_the_table_offers_save_anyway_only_with_a_held_rate():
    held = {
        "notices": ["$70.0000 per mile is unusually high. Did you mean 0.70?"],
        "year": 2026, "rate_per_mi": "70.0", "mid_year": "", "rate_h2_per_mi": "",
        "h2_start_month": 7,
    }
    body = _render(rate_confirm=held)
    assert "$70.0000 per mile is unusually high. Did you mean 0.70?" in body
    assert 'hx-post="/settings/rates"' in body
    assert '<input type="hidden" name="confirm_high_rate" value="1">' in body
    assert '<input type="hidden" name="rate_per_mi" value="70.0">' in body
    assert "Save anyway" in body

    plain = _render()
    assert "Save anyway" not in plain and "confirm_high_rate" not in plain


@pytest.mark.parametrize("year", [0, -1, 10000])
def test_a_year_outside_1_to_9999_is_a_400_before_any_database_work(year):
    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(_upsert()(
            None, year=year, rate_per_mi=0.7, mid_year="", rate_h2_per_mi="",
            h2_start_month=7, confirm_high_rate="", user={"sub": "test"},
        ))
    assert exc_info.value.status_code == 400
    assert "9999" in exc_info.value.detail
