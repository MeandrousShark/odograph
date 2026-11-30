"""The rates route holds a rate above 5 for confirmation, and the month
summary counts trips against the stored rows."""
from __future__ import annotations

from datetime import datetime

import pytest

import app.ui.trips as trips_ui
from app.account_context import account_id
from app.rates import load_rates
from test_carried_rate_routes_db import TEST_DB, TZ, USER, _endpoint, _insert_trip, _request, _scenario

pytestmark = pytest.mark.skipif(not TEST_DB, reason="set TEST_DATABASE_URL to run DB-backed tests")

UPSERT = _endpoint("/settings/rates", "POST")


async def _saved(pool, year: int):
    async with pool.connection() as conn:
        cur = await conn.execute(
            "SELECT rate_per_mi::float, rate_h2_per_mi::float FROM mileage_rates "
            "WHERE account_id = %s AND year = %s", (account_id(conn), year))
        return await cur.fetchone()


async def _post(pool, year=2099, rate=0.7, mid_year="", h2="", confirm=""):
    return await UPSERT(
        _request(pool), year=year, rate_per_mi=rate, mid_year=mid_year, rate_h2_per_mi=h2,
        h2_start_month=7, confirm_high_rate=confirm, user=USER,
    )


def test_a_rate_of_70_is_held_until_confirmed():
    async def run(pool):
        held = await _post(pool, rate=70)
        body = held.body.decode()
        assert held.status_code == 200
        assert "$70.0000 per mile is unusually high. Did you mean 0.70?" in body
        assert "Save anyway" in body
        assert await _saved(pool, 2099) is None

        saved = await _post(pool, rate=70, confirm="1")
        assert saved.status_code == 200
        assert "Save anyway" not in saved.body.decode()
        assert await _saved(pool, 2099) == (70.0, None)
    _scenario(run)


def test_a_second_half_rate_of_70_is_held_until_confirmed():
    async def run(pool):
        held = await _post(pool, rate=0.7, mid_year="1", h2="70")
        assert "(second half) is unusually high" in held.body.decode()
        assert await _saved(pool, 2099) is None

        await _post(pool, rate=0.7, mid_year="1", h2="70", confirm="1")
        assert await _saved(pool, 2099) == (0.7, 70.0)
    _scenario(run)


def test_a_high_second_half_rate_is_ignored_while_mid_year_is_off():
    async def run(pool):
        saved = await _post(pool, rate=0.7, mid_year="", h2="70")
        assert "Save anyway" not in saved.body.decode()
        assert await _saved(pool, 2099) == (0.7, None)
    _scenario(run)


def test_a_rate_of_exactly_5_saves_without_confirmation():
    async def run(pool):
        await _post(pool, rate=5)
        assert await _saved(pool, 2099) == (5.0, None)
    _scenario(run)


def test_the_month_summary_leaves_not_my_vehicle_trips_out_of_its_count():
    async def run(pool):
        async with pool.connection() as conn:
            rates = await load_rates(conn)
            await _insert_trip(conn, datetime(2026, 3, 10, 9, tzinfo=TZ), "business")
            await _insert_trip(conn, datetime(2026, 3, 11, 9, tzinfo=TZ), "business")
            other = await _insert_trip(conn, datetime(2026, 3, 12, 9, tzinfo=TZ), "business")
            await conn.execute("UPDATE trips SET exclusion = 'not_my_vehicle' WHERE id = %s", (other,))

            summary = await trips_ui._fetch_month_summary(
                conn, TZ, 2026, 3, rates, "", None, None, None, "", "")
            assert summary["trip_count"] == 2
            assert summary["business_m"] == pytest.approx(2 * 1609.344)

            # Excluding the last counted trip updates the summary to zero
            # trips rather than dropping it and leaving the old figures.
            await conn.execute(
                "UPDATE trips SET exclusion = 'not_my_vehicle' WHERE account_id = %s "
                "AND started_at >= '2026-03-01' AND started_at < '2026-04-01'", (account_id(conn),))
            summary = await trips_ui._fetch_month_summary(
                conn, TZ, 2026, 3, rates, "", None, None, None, "", "")
            assert summary is not None
            assert (summary["trip_count"], summary["total_m"], summary["business_m"]) == (0, 0.0, 0.0)

            # A month with no rows at all has no summary.
            assert await trips_ui._fetch_month_summary(
                conn, TZ, 2026, 4, rates, "", None, None, None, "", "") is None
    _scenario(run)


def test_the_archive_shows_a_month_of_only_not_my_vehicle_trips_as_zero_trips():
    from test_trip_search_db import _archive, _insert_trip as insert_with_exclusion

    async def run(pool):
        async with pool.connection() as conn:
            await insert_with_exclusion(
                conn, datetime(2026, 5, 10, 9, tzinfo=TZ), category="business",
                exclusion="not_my_vehicle")
            await insert_with_exclusion(conn, datetime(2026, 6, 10, 9, tzinfo=TZ), category="business")
        response = await _archive(pool)
        months = {(m["year"], m["month_num"]): m for m in response.context["months"]}
        assert months[(2026, 5)]["trip_count"] == 0
        assert months[(2026, 6)]["trip_count"] == 1
        assert "0 trips" in response.body.decode()
    _scenario(run)
