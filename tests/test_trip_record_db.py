"""scripts/trip_record.py against a real database and the app's own report code."""
from __future__ import annotations

import asyncio
import json
import os
import struct
import subprocess
import sys
from datetime import datetime, timedelta
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from openpyxl import load_workbook

from app.account_context import account_id
from app.db import make_pool
from app.export import to_report_xlsx
from app.expense_ledger import EXPENSE_FIELDS
from app.trip_writes import UPDATE_FIELDS
from app.ui.reports import _build_annual_report_data
from conftest import add_test_account, reset_account_db, reset_db, seed_tracking_device

TEST_DB = os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not TEST_DB, reason="set TEST_DATABASE_URL for disposable DB tests")

REPO_ROOT = Path(__file__).resolve().parents[1]
TZ = ZoneInfo("America/Los_Angeles")

# Stands in for psql: runs its stdin in one session and prints each row.
_PSQL = """
import os, sys, psycopg
with psycopg.connect(os.environ["DATABASE_URL"], autocommit=True) as conn:
    if sys.argv[1] != "postgres":
        conn.execute("SET ROLE " + sys.argv[1])
    cur = conn.execute(sys.stdin.read())
    while True:
        if cur.description:
            for row in cur:
                print(row[0])
        if not cur.nextset():
            break
"""


def _capture(mode, directory, name, *command, **extra):
    env = {**os.environ, **extra, "DATABASE_URL": TEST_DB, "SESSION_SECRET": "x" * 64,
           "PATH": f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}"}
    return subprocess.run(
        [sys.executable, "scripts/trip_record.py", mode, "--dir", str(directory), "--name", name, "--", *command],
        cwd=REPO_ROOT, env=env, capture_output=True, text=True, timeout=50)


async def _seed_account(conn):
    owner = account_id(conn)
    device = await seed_tracking_device(conn)
    vehicle = (await (await conn.execute("SELECT id FROM vehicles WHERE account_id = %s", (owner,))).fetchone())[0]
    await conn.execute("UPDATE account_settings SET display_tz = %s WHERE account_id = %s", (str(TZ), owner))

    async def manual(started_at, category, meters, **columns):
        values = {"account_id": owner, "device": "manual", "source": "manual", "started_at": started_at,
                  "ended_at": started_at + timedelta(minutes=30), "distance_m": meters, "category": category,
                  "vehicle_id": vehicle, **columns}
        cur = await conn.execute(
            f"INSERT INTO trips ({', '.join(values)}) VALUES ({', '.join(['%s'] * len(values))}) RETURNING id",
            tuple(values.values()))
        return (await cur.fetchone())[0]

    # Already 2026 in UTC, still 2025 in the account's time zone.
    late = await manual(datetime(2025, 12, 31, 20, tzinfo=TZ), "business", 16093.44, purpose="Client",
                        notes="first line\nsecond \u00e9 line")
    await manual(datetime(2025, 6, 1, 9, tzinfo=TZ), "business", 1609.344, exclusion="not_deductible")
    await manual(datetime(2024, 6, 1, 9, tzinfo=TZ), "unclassified", 1609.344)
    await conn.execute(
        "INSERT INTO expenses (account_id, vehicle_id, incurred_on, category, amount, treatment, trip_id) "
        "VALUES (%s, %s, '2025-12-31', 'parking', 7.25, 'fully_business', %s)", (owner, vehicle, late))
    point = (await (await conn.execute(
        "INSERT INTO points (account_id, tracking_device_id, device, recorded_at, geom) "
        "VALUES (%s, %s, 'phone', '2025-05-01 10:00+00', ST_GeogFromText('POINT(-122.3 47.6)')) RETURNING id",
        (owner, device))).fetchone())[0]
    for kind, start, end, at in (("force", None, None, point),
                                 ("suppress", "2025-04-01 10:00+00", "2025-04-01 10:10+00", None),
                                 ("discard", "2025-03-01 10:00+00", "2025-03-01 10:10+00", None)):
        await conn.execute(
            "INSERT INTO trip_boundary_overrides (account_id, tracking_device_id, device, kind, "
            "range_start, range_end, point_id) VALUES (%s, %s, 'phone', %s, %s, %s, %s)",
            (owner, device, kind, start, end, at))
    return late


def test_captures_cover_every_account_and_reuse_the_report(tmp_path):
    psql = tmp_path / "psql.py"
    psql.write_text(_PSQL)
    records = tmp_path / "records"
    # Python zone rules that differ from the database's: here the zone is UTC.
    zones = tmp_path / "zones"
    (zones / "America").mkdir(parents=True)
    stamp = b"TZif2" + bytes(15)
    utc = (stamp + struct.pack(">6l", 0, 0, 0, 0, 1, 4) + struct.pack(">lbb", 0, 0, 0) + b"UTC\0") * 2 + b"\nUTC0\n"
    for key in ("UTC", TZ.key):
        (zones / key).write_bytes(utc)

    async def run():
        raw = make_pool(TEST_DB)
        await raw.open(wait=True)
        try:
            first = await reset_account_db(raw)
            second = await add_test_account(raw, 99)
            async with first.connection() as conn:
                late = await _seed_account(conn)
            async with second.connection() as conn:
                await _seed_account(conn)
            request = SimpleNamespace(state=SimpleNamespace(
                account_pool=first, config=SimpleNamespace(display_tz=TZ)))
            data = await _build_annual_report_data(request, 2025)
            async with raw.connection() as conn:
                await conn.execute("UPDATE accounts SET is_enabled = false WHERE id = 99")
            results = [
                await asyncio.to_thread(_capture, "trips", records, "all", sys.executable, str(psql), "postgres"),
                await asyncio.to_thread(_capture, "trips", records, "hidden", sys.executable, str(psql),
                                        "odograph_runtime"),
                await asyncio.to_thread(_capture, "figures", records, "all", "env"),
                await asyncio.to_thread(_capture, "figures", records, "other-rules", "env", PYTHONTZPATH=str(zones)),
            ]
            return late, data, results
        finally:
            await reset_db(raw)
            await raw.close()

    late, data, (trips, hidden, figures, other_rules) = asyncio.run(run())

    assert trips.returncode == 0, trips.stderr
    lines = (records / "all.trips").read_text().splitlines()
    assert lines.pop() == "== complete 6 6 =="
    split = lines.index("== removed_or_reshaped ==")
    rows = [json.loads(line) for line in lines[1:split]]
    assert [row["account_id"] for row in rows] == [41] * 3 + [99] * 3
    trip = next(row for row in rows if row["trip_id"] == late)
    assert trip["notes"] == "first line\nsecond \u00e9 line"
    assert trip["started_at"] == "2026-01-01T04:00:00+00:00"
    assert [(e["category"], e["amount"]) for e in trip["expenses"]] == [("parking", 7.25)]
    assert rows[1]["exclusion"] == "not_deductible"
    assert [json.loads(line)["kind"] for line in lines[split + 1:]] == ["discard", "suppress", "force"] * 2

    # A login that row security would hide rows from cannot make a capture.
    assert hidden.returncode == 2
    assert "row-level security" not in hidden.stderr
    assert "row-level security" in (records / "hidden.trips.error-1").read_text()
    assert not (records / "hidden.trips").exists()

    assert figures.returncode == 0, figures.stderr
    years = [json.loads(line) for line in (records / "all.figures").read_text().splitlines()[1:-1]]
    assert not any("account" in row for row in years)
    assert [(row["account_id"], row["year"], row["timezone"]) for row in years] == [
        (41, 2024, str(TZ)), (41, 2025, str(TZ))]
    book = load_workbook(BytesIO(to_report_xlsx(
        data.report, data.trips, data.rates, data.tz, data.odometer_coverage, data.expense_report, data.expenses)))
    cells = [[cell for cell in row if cell is not None] for row in book["Summary"].iter_rows(values_only=True)]
    # The headline figures and business-use shares are recorded as 1.x's text.
    headline = {"Business share": f"{data.report.business_pct:.1f}%",
                "Total deduction": f"${data.report.total_deduction:,.2f}"}
    expected = [[row[0], headline[row[0]]] if row and row[0] in headline else row for row in cells]
    for line in data.expense_report.comparisons:
        row = next(row for row in expected if row[:1] == [line.vehicle_name] and len(row) > 5)
        row[3] = f"{line.business_pct * 100:.1f}%"
    assert years[1]["summary"] == expected
    assert ["Business miles", 10.0] in expected

    # The report's own zone rules choose the years, not the database's.
    assert other_rules.returncode == 0, other_rules.stderr
    years = [json.loads(line) for line in (records / "other-rules.figures").read_text().splitlines()[1:-1]]
    assert [row["year"] for row in years] == [2024, 2025, 2026]
    assert ["Business miles", 10.0] in years[2]["summary"]


def test_a_change_to_every_editable_field_is_found(tmp_path):
    psql = tmp_path / "psql.py"
    psql.write_text(_PSQL)
    records = tmp_path / "records"

    async def run():
        raw = make_pool(TEST_DB)
        await raw.open(wait=True)
        try:
            pool = await reset_account_db(raw)
            async with pool.connection() as conn:
                owner = account_id(conn)
                late = await _seed_account(conn)
            results = [await asyncio.to_thread(
                _capture, "trips", records, "before", sys.executable, str(psql), "postgres")]
            async with pool.connection() as conn:
                vehicle, place = [(await (await conn.execute(sql, (owner,))).fetchone())[0] for sql in (
                    "INSERT INTO vehicles (account_id, name) VALUES (%s, 'Second') RETURNING id",
                    "INSERT INTO places (account_id, name, kind, geom, radius_m) VALUES "
                    "(%s, 'Home', 'home', ST_GeogFromText('POINT(-122.3 47.6)'), 100) RETURNING id")]
                await conn.execute(
                    "UPDATE trips SET category = 'personal', purpose = 'Other', notes = 'other', vehicle_id = %s, "
                    "exclusion = 'not_deductible', start_label = 'Here', end_label = 'There', "
                    "started_at = started_at - interval '1 minute', ended_at = ended_at + interval '1 minute', "
                    "distance_m = 5, distance_snapped_m = 6 WHERE id = %s", (vehicle, late))
                await conn.execute(
                    "UPDATE trips SET start_place_id = %s, end_place_id = %s WHERE exclusion = 'not_deductible' "
                    "AND id <> %s", (place, place, late))
                await conn.execute(
                    "UPDATE expenses SET vehicle_id = %s, incurred_on = '2025-12-30', category = 'tolls', "
                    "amount = 7.26, treatment = 'business_use_allocated', notes = 'other'", (vehicle,))
            results.append(await asyncio.to_thread(
                _capture, "trips", records, "after", sys.executable, str(psql), "postgres"))
            async with pool.connection() as conn:
                await conn.execute("UPDATE expenses SET trip_id = NULL")
            results.append(await asyncio.to_thread(
                _capture, "trips", records, "unlinked", sys.executable, str(psql), "postgres"))
            return results
        finally:
            await reset_db(raw)
            await raw.close()

    for result in asyncio.run(run()):
        assert result.returncode == 0, result.stderr

    def changed(before, after):
        result = subprocess.run(
            [sys.executable, "scripts/trip_record.py", "compare", "--dir", str(records), before, after],
            cwd=REPO_ROOT, capture_output=True, text=True, timeout=50)
        assert result.returncode == 1, result.stderr
        return {line.strip() for line in result.stdout.splitlines() if line.startswith("  ")}

    expense = {f"expense {field}: 1" for field in EXPENSE_FIELDS if field != "trip_id"}
    assert changed("before", "after") == expense | {f"{field}: 1" for field in (
        *UPDATE_FIELDS, "vehicle", "displayed_distance_m", "start_place_id", "end_place_id")}
    assert changed("after", "unlinked") == expense
