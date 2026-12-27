"""DB-backed tests for the odometer settings CRUD routes. Route
handlers are invoked directly, same convention
tests/test_ui_merge_db.py uses: `dependencies=[Depends(require_csrf)]` is a
router-level concern the ASGI app enforces, not something calling the
Python function directly exercises, so these tests skip straight past it.
"""
from __future__ import annotations

import asyncio
import functools
import os
import re
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from starlette.middleware.sessions import SessionMiddleware

from app.db import make_pool
from app.account_context import account_id
from personal_support import configure_personal_app, personal_request
from prepared_report_support import report_response
from app.main import make_templates
from app.rates import METERS_PER_MILE
from app.ui import make_router
from conftest import reset_account_db

TEST_DB = os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not TEST_DB, reason="set TEST_DATABASE_URL to run DB-backed tests")

TZ = ZoneInfo("America/Los_Angeles")
USER = {"sub": "test"}


@functools.cache
def _routes():
    return tuple(make_router().routes)


def _endpoint(path: str):
    for route in _routes():
        if getattr(route, "path", None) == path:
            return route.endpoint
    raise AssertionError(f"route {path} missing")


def _request(pool):
    return personal_request(SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(
            pool=pool,
            config=SimpleNamespace(display_tz=TZ),
            templates=make_templates(SimpleNamespace(display_tz=TZ, app_version="test")),
        )),
        session={"csrf": "token"},
    ))


async def _create_vehicle(conn, name: str) -> int:
    cur = await conn.execute('INSERT INTO vehicles (account_id, name) VALUES (%s, %s) RETURNING id', (
                                                                                                         account_id(conn),
                                                                                                         name,
                                                                                                     ))
    return (await cur.fetchone())[0]


async def _insert_trip(
    conn, vehicle_id: int, started_at: datetime, distance_m: float,
    exclusion: str | None = None,
) -> None:
    await conn.execute(
        "INSERT INTO trips (account_id, device, source, started_at, ended_at, distance_m, "
        "vehicle_id, exclusion) VALUES (%s, 'manual', 'manual', %s, %s, %s, %s, %s)",
        (
            account_id(conn),
            started_at,
            started_at + timedelta(minutes=15),
            distance_m,
            vehicle_id,
            exclusion,
        ),
    )


async def _reading_rows(conn, vehicle_id: int):
    cur = await conn.execute(
        "SELECT recorded_at, odometer_m, note FROM odometer_readings "
        "WHERE vehicle_id = %s ORDER BY recorded_at",
        (vehicle_id,),
    )
    return await cur.fetchall()


async def _add_delete_scenario():
    raw_pool = make_pool(TEST_DB)
    await raw_pool.open(wait=True)
    try:
        pool = await reset_account_db(raw_pool)
        async with pool.connection() as conn:
            truck_id = await _create_vehicle(conn, "Truck")
            # Detected 60mi in the interval, so a 100mi-delta reading pair
            # produces a 60% coverage / 40mi gap interval.
            await _insert_trip(
                conn, truck_id, datetime(2026, 1, 5, 12, tzinfo=timezone.utc), 60 * 1609.344
            )
            await _insert_trip(
                conn, truck_id, datetime(2026, 1, 5, 13, tzinfo=timezone.utc),
                40 * 1609.344, "not_my_vehicle",
            )

        add = _endpoint("/settings/odometer")
        delete = _endpoint("/settings/odometer/{reading_id}/delete")

        request = _request(pool)
        await add(
            request, vehicle_id=truck_id, date="2026-01-01", time="00:00",
            value=1000.0, note="first", user=USER,
        )
        await add(
            request, vehicle_id=truck_id, date="2026-01-10", time="00:00",
            value=1100.0, note="second", user=USER,
        )

        async with pool.connection() as conn:
            rows = await _reading_rows(conn, truck_id)
        assert len(rows) == 2
        # 100 mi entry stores 160934.4 m.
        assert rows[0][1] == pytest.approx(1000 * 1609.344)
        assert rows[1][1] == pytest.approx(1100 * 1609.344)

        from app.ui import _fetch_odometer_context
        async with pool.connection() as conn:
            context = await _fetch_odometer_context(conn)
        entry = next(e for e in context if e["vehicle"]["id"] == truck_id)
        assert len(entry["readings"]) == 2
        # Newest first.
        assert entry["readings"][0]["note"] == "second"
        assert len(entry["intervals"]) == 1
        iv = entry["intervals"][0]
        assert iv.odometer_delta_m == pytest.approx(100 * 1609.344)
        assert iv.detected_m == pytest.approx(60 * 1609.344)
        assert iv.coverage == pytest.approx(0.6)
        assert iv.data_error is False

        async with pool.connection() as conn:
            cur = await conn.execute(
                "SELECT id FROM odometer_readings WHERE vehicle_id = %s ORDER BY recorded_at",
                (truck_id,),
            )
            reading_ids = [r[0] for r in await cur.fetchall()]

        await delete(request, reading_id=reading_ids[1], user=USER)
        async with pool.connection() as conn:
            rows = await _reading_rows(conn, truck_id)
            context = await _fetch_odometer_context(conn)
        assert len(rows) == 1
        entry = next(e for e in context if e["vehicle"]["id"] == truck_id)
        # Fewer than two readings again: no intervals, not a crash.
        assert entry["intervals"] == []
    finally:
        await raw_pool.close()


def test_add_and_delete_reading_recomputes_reconciliation():
    asyncio.run(_add_delete_scenario())


async def _fk_violation_scenario():
    raw_pool = make_pool(TEST_DB)
    await raw_pool.open(wait=True)
    try:
        pool = await reset_account_db(raw_pool)
        add = _endpoint("/settings/odometer")
        request = _request(pool)
        with pytest.raises(HTTPException) as exc_info:
            await add(
                request, vehicle_id=999999, date="2026-01-01", time="00:00",
                value=1000.0, note="", user=USER,
            )
        assert exc_info.value.status_code == 400
    finally:
        await raw_pool.close()


def test_add_reading_unknown_vehicle_returns_400():
    asyncio.run(_fk_violation_scenario())


async def _invalid_input_scenario():
    raw_pool = make_pool(TEST_DB)
    await raw_pool.open(wait=True)
    try:
        pool = await reset_account_db(raw_pool)
        async with pool.connection() as conn:
            truck_id = await _create_vehicle(conn, "Truck")
        add = _endpoint("/settings/odometer")
        request = _request(pool)

        with pytest.raises(HTTPException) as bad_value:
            await add(
                request, vehicle_id=truck_id, date="2026-01-01", time="00:00",
                value=0, note="", user=USER,
            )
        assert bad_value.value.status_code == 400

        with pytest.raises(HTTPException) as bad_date:
            await add(
                request, vehicle_id=truck_id, date="not-a-date", time="00:00",
                value=1000.0, note="", user=USER,
            )
        assert bad_date.value.status_code == 400
    finally:
        await raw_pool.close()


def test_add_reading_rejects_invalid_value_and_date():
    asyncio.run(_invalid_input_scenario())


async def _duplicate_reading_scenario():
    raw_pool = make_pool(TEST_DB)
    await raw_pool.open(wait=True)
    try:
        pool = await reset_account_db(raw_pool)
        async with pool.connection() as conn:
            truck_id = await _create_vehicle(conn, "Truck")
        add = _endpoint("/settings/odometer")
        request = _request(pool)
        await add(
            request, vehicle_id=truck_id, date="2026-01-01", time="00:00",
            value=1000.0, note="", user=USER,
        )
        with pytest.raises(HTTPException) as exc_info:
            await add(
                request, vehicle_id=truck_id, date="2026-01-01", time="00:00",
                value=1000.0, note="", user=USER,
            )
        assert exc_info.value.status_code == 400
    finally:
        await raw_pool.close()


def test_add_duplicate_reading_same_vehicle_and_instant_returns_400():
    asyncio.run(_duplicate_reading_scenario())


async def _report_page_scenario():
    raw_pool = make_pool(TEST_DB)
    await raw_pool.open(wait=True)
    try:
        pool = await reset_account_db(raw_pool)
        async with pool.connection() as conn:
            truck_id = await _create_vehicle(conn, "Truck")
            await _insert_trip(
                conn, truck_id, datetime(2026, 3, 15, 12, tzinfo=timezone.utc), 60 * 1609.344
            )
            await _insert_trip(
                conn, truck_id, datetime(2026, 3, 15, 13, tzinfo=timezone.utc),
                40 * 1609.344, "not_my_vehicle",
            )
            await conn.execute(
                "INSERT INTO odometer_readings (account_id, vehicle_id, recorded_at, odometer_m) "
                "VALUES (%s, %s, %s, %s), (41, %s, %s, %s)",
                (
                    account_id(conn),
                    truck_id,
                    datetime(2026, 3, 1, tzinfo=timezone.utc),
                    1000 * 1609.344,
                    truck_id,
                    datetime(2026, 9, 1, tzinfo=timezone.utc),
                    1100 * 1609.344,
                ),
            )

        request = _request(pool)
        response = await report_response(pool, "/report/2026", request.state.config)
        assert response.status_code == 200
        body = response.body.decode()
        assert "Odometer coverage" in body
        assert "GPS captured 60.0% of odometer miles (40.0 mi unaccounted)" in body

        export_response = await report_response(pool, "/report/2026/export", request.state.config)
        assert export_response.status_code == 200

        from io import BytesIO

        from openpyxl import load_workbook
        wb = load_workbook(BytesIO(export_response.body))
        summary_text = " ".join(
            str(c.value) for row in wb["Summary"].iter_rows() for c in row if c.value
        )
        assert "Odometer reconciliation" in summary_text
        assert "60.0%" in summary_text
    finally:
        await raw_pool.close()


def test_report_page_and_export_include_odometer_coverage_when_readings_exist():
    asyncio.run(_report_page_scenario())


async def _fully_bracketed_scenario():
    raw_pool = make_pool(TEST_DB)
    await raw_pool.open(wait=True)
    try:
        pool = await reset_account_db(raw_pool)
        async with pool.connection() as conn:
            truck_id = await _create_vehicle(conn, "Truck")
            await _insert_trip(
                conn, truck_id, datetime(2026, 6, 15, 12, tzinfo=timezone.utc), 60 * 1609.344
            )
            # Readings exactly at the report year's local start and the
            # following year's local start -- the boundary case the
            # `<= next_year_start` fetch (rather than `<`) exists to include.
            await conn.execute(
                "INSERT INTO odometer_readings (account_id, vehicle_id, recorded_at, odometer_m) "
                "VALUES (%s, %s, %s, %s), (41, %s, %s, %s)",
                (
                    account_id(conn),
                    truck_id,
                    datetime(2026, 1, 1, tzinfo=TZ),
                    1000 * 1609.344,
                    truck_id,
                    datetime(2027, 1, 1, tzinfo=TZ),
                    1100 * 1609.344,
                ),
            )

        from app.ui import _fetch_year_odometer_coverage
        trips = [{
            "vehicle_id": truck_id, "vehicle_name": "Truck",
            "started_at": datetime(2026, 6, 15, 12, tzinfo=timezone.utc),
            "display_distance_m": 60 * 1609.344,
        }]
        coverage = await _fetch_year_odometer_coverage(pool, TZ, 2026, trips)
        assert len(coverage) == 1
        assert coverage[0].fully_bracketed is True

        request = _request(pool)
        response = await report_response(pool, "/report/2026", request.state.config)
        assert response.status_code == 200
        body = response.body.decode()
        assert "GPS captured 60.0% of odometer miles (40.0 mi unaccounted)" in body
        assert "partial-year" not in body
    finally:
        await raw_pool.close()


def test_odometer_coverage_fully_bracketed_when_readings_land_on_year_boundaries():
    asyncio.run(_fully_bracketed_scenario())


async def _report_page_no_readings_scenario():
    raw_pool = make_pool(TEST_DB)
    await raw_pool.open(wait=True)
    try:
        pool = await reset_account_db(raw_pool)
        async with pool.connection() as conn:
            truck_id = await _create_vehicle(conn, "Truck")
            await _insert_trip(
                conn, truck_id, datetime(2026, 3, 15, 12, tzinfo=timezone.utc), 60 * 1609.344
            )

        request = _request(pool)
        response = await report_response(pool, "/report/2026", request.state.config)
        assert response.status_code == 200
        body = response.body.decode()
        assert "Odometer coverage" not in body
    finally:
        await raw_pool.close()


def test_report_page_omits_odometer_section_with_no_readings():
    asyncio.run(_report_page_no_readings_scenario())


async def _all_categories_counted_scenario():
    raw_pool = make_pool(TEST_DB)
    await raw_pool.open(wait=True)
    try:
        pool = await reset_account_db(raw_pool)
        async with pool.connection() as conn:
            truck_id = await _create_vehicle(conn, "Truck")
            # One of each category plus both exclusions, all inside the
            # [r1, r2) interval. Non-deductible miles remain in reconciliation,
            # while miles from a vehicle the maintainer does not own leave it.
            await conn.execute(
                "INSERT INTO trips (account_id, device, source, started_at, ended_at, distance_m, "
                "vehicle_id, category, exclusion) VALUES (%(owner)s, 'manual', 'manual', %(t)s, "
                "%(t)s + interval '15 minutes', %(business)s, %(v)s, 'business', NULL), (%(owner)s,"
                " 'manual', 'manual', %(t)s, %(t)s + interval '15 minutes', %(personal)s, %(v)s, "
                "'personal', NULL), (%(owner)s, 'manual', 'manual', %(t)s, %(t)s + interval '15 "
                "minutes', %(unclassified)s, %(v)s, 'unclassified', NULL), (%(owner)s, 'manual', "
                "'manual', %(t)s, %(t)s + interval '15 minutes', %(nondeductible)s, %(v)s, "
                "'business', 'not_deductible'), (%(owner)s, 'manual', 'manual', %(t)s, %(t)s + "
                "interval '15 minutes', %(not_mine)s, %(v)s, 'business', 'not_my_vehicle')",
                {
                    "owner": account_id(conn),
                    "t": datetime(2026, 1, 5, 12, tzinfo=timezone.utc),
                    "business": 20 * 1609.344,
                    "personal": 15 * 1609.344,
                    "unclassified": 10 * 1609.344,
                    "nondeductible": 5 * 1609.344,
                    "not_mine": 50 * 1609.344,
                    "v": truck_id,
                },
            )
            await conn.execute(
                "INSERT INTO odometer_readings (account_id, vehicle_id, recorded_at, odometer_m) "
                "VALUES (%s, %s, %s, %s), (41, %s, %s, %s)",
                (
                    account_id(conn),
                    truck_id,
                    datetime(2026, 1, 1, tzinfo=timezone.utc),
                    1000 * 1609.344,
                    truck_id,
                    datetime(2026, 1, 10, tzinfo=timezone.utc),
                    1100 * 1609.344,
                ),
            )

        from app.ui import _fetch_odometer_context
        async with pool.connection() as conn:
            context = await _fetch_odometer_context(conn)
        entry = next(e for e in context if e["vehicle"]["id"] == truck_id)
        assert len(entry["intervals"]) == 1
        iv = entry["intervals"][0]
        assert iv.detected_m == pytest.approx((20 + 15 + 10 + 5) * 1609.344)
    finally:
        await raw_pool.close()


def test_reconciliation_detected_distance_counts_all_trip_categories():
    asyncio.run(_all_categories_counted_scenario())


def _scenario(run) -> None:
    async def wrapped():
        raw_pool = make_pool(TEST_DB)
        await raw_pool.open(wait=True)
        try:
            pool = await reset_account_db(raw_pool)
            async with pool.connection() as conn:
                truck_id = await _create_vehicle(conn, "Truck")
            await run(pool, truck_id)
        finally:
            await raw_pool.close()

    asyncio.run(wrapped())


# 1e305 miles is finite in meters; 1e308 overflows to infinity.
@pytest.mark.parametrize("miles", [10_000_000.1, 1e305, 1e308])
def test_add_reading_above_the_bound_is_refused_and_stores_nothing(miles):
    async def run(pool, truck_id):
        with pytest.raises(HTTPException) as exc_info:
            await _endpoint("/settings/odometer")(
                _request(pool), vehicle_id=truck_id, date="2026-01-01", time="00:00",
                value=miles, note="", user=USER,
            )
        assert exc_info.value.status_code == 400
        assert exc_info.value.detail == "Invalid odometer value"
        async with pool.connection() as conn:
            assert await _reading_rows(conn, truck_id) == []

    _scenario(run)


@pytest.mark.parametrize("miles", [84_321.4, 10_000_000.0])
def test_add_reading_up_to_the_bound_is_stored(miles):
    async def run(pool, truck_id):
        await _endpoint("/settings/odometer")(
            _request(pool), vehicle_id=truck_id, date="2026-01-01", time="00:00",
            value=miles, note="", user=USER,
        )
        async with pool.connection() as conn:
            rows = await _reading_rows(conn, truck_id)
        assert [row[1] for row in rows] == [miles * METERS_PER_MILE]

    _scenario(run)


def test_stored_infinite_reading_is_listed_in_settings_and_can_be_deleted():
    async def run(pool, truck_id):
        async with pool.connection() as conn:
            cur = await conn.execute(
                "INSERT INTO odometer_readings (account_id, vehicle_id, recorded_at, odometer_m) "
                "VALUES (%s, %s, %s, 'Infinity') RETURNING id",
                (account_id(conn), truck_id, datetime(2026, 1, 1, tzinfo=timezone.utc)),
            )
            (reading_id,) = await cur.fetchone()

        app = FastAPI()
        configure_personal_app(app, pool)
        app.state.config = SimpleNamespace(
            dev_no_auth=True, display_tz=timezone.utc,
            geocode_provider=None, app_version="test", app_git_revision="test",
        )
        app.state.templates = make_templates(app.state.config)
        app.add_middleware(SessionMiddleware, secret_key="test-secret")
        app.include_router(make_router())
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver",
        ) as client:
            page = await client.get("/settings")
            assert page.status_code == 200
            assert f'id="odometer-{reading_id}"' in page.text
            csrf = re.search(r'X-CSRF-Token": "([^"]+)"', page.text).group(1)

            deleted = await client.post(
                f"/settings/odometer/{reading_id}/delete", headers={"X-CSRF-Token": csrf},
            )
        assert deleted.status_code == 200
        assert f'id="odometer-{reading_id}"' not in deleted.text
        async with pool.connection() as conn:
            assert await _reading_rows(conn, truck_id) == []

    _scenario(run)
