"""Migration 052 corrects the flat 2026 rate and leaves every other rate alone."""
from __future__ import annotations

import asyncio
import os
import shutil
from decimal import Decimal

import pytest

import app.db as db_module
from app.account_context import AccountPool, AccountPrincipal
from app.accounts import create_admin
from app.application_roles import prepare_application_roles
from app.db import MIGRATIONS_DIR, make_pool, run_migrations
from app.invitations import issue_invitation, redeem_invitation
from app.portable import importer
from app.portable.normalize import normalize_bundle
from conftest import drop_and_recreate_schema, provisioned_role_pools
from tests.historical_schema import prepare_historical_roles, run_historical_migrations

TEST_DB = os.environ.get("TEST_DATABASE_URL")
pytestmark = [pytest.mark.skipif(not TEST_DB, reason="requires disposable PostGIS"),
              pytest.mark.usefixtures("restores_test_schema_after_module")]

FLAT = (Decimal("0.7250"), None, None)
SPLIT = (Decimal("0.7250"), Decimal("0.7600"), 7)
RATE_COLUMNS = "rate_per_mi,rate_h2_per_mi,h2_start_month"
# account id: (is_enabled, deletion scheduled, 2026 rate before, 2026 rate after)
ACCOUNTS = {
    101: (True, False, FLAT, SPLIT),
    102: (False, False, FLAT, SPLIT),
    103: (False, True, FLAT, SPLIT),
    104: (True, False, (Decimal("0.725"), None, None), SPLIT),
    105: (True, False, (Decimal("0.725123"), None, None), (Decimal("0.725123"), None, None)),
    106: (True, False, (Decimal("0.7000"), None, None), (Decimal("0.7000"), None, None)),
    107: (True, False, (Decimal("0.7250"), Decimal("0.7500"), 9), (Decimal("0.7250"), Decimal("0.7500"), 9)),
    108: (True, False, SPLIT, SPLIT),
    109: (True, False, None, None),
}
CORRECTED = {account for account, (_, _, before, after) in ACCOUNTS.items() if before != after}


async def _schema_51(pool, tmp_path, monkeypatch) -> int:
    """A provisioned schema 51 with ACCOUNTS; returns the administrator's id."""
    through_051 = tmp_path / "through_051"
    through_051.mkdir()
    for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
        if int(path.name.split("_", 1)[0]) <= 51:
            shutil.copy(path, through_051 / path.name)
    await drop_and_recreate_schema(pool)
    monkeypatch.setattr(db_module, "MIGRATIONS_DIR", through_051)
    await run_migrations(pool)
    monkeypatch.setattr(db_module, "MIGRATIONS_DIR", MIGRATIONS_DIR)
    await prepare_historical_roles(TEST_DB)
    async with pool.connection() as conn:
        admin = await create_admin(conn, "admin@example.invalid", "unused-test-hash")
        # More accounts than the default storage budget funds.
        await conn.execute(
            "SELECT public.storage_configure_limits(NULL,NULL,NULL,%s,%s)", (100 * 2**30, 2**30))
        for account, (enabled, deleting, rate, _) in ACCOUNTS.items():
            await conn.execute(
                "INSERT INTO accounts(id,email,password_hash,is_enabled,deletion_deadline) "
                "VALUES(%s,%s,'unused',%s,CASE WHEN %s THEN now()+interval '7 days' END)",
                (account, f"{account}@example.invalid", enabled, deleting))
            await conn.execute("INSERT INTO account_settings(account_id) VALUES(%s)", (account,))
            # Other years at 0.7250 must not match either.
            rows = {2025: FLAT, 2027: FLAT, **({2026: rate} if rate else {})}
            for year, values in rows.items():
                await conn.execute(
                    f"INSERT INTO mileage_rates(account_id,year,{RATE_COLUMNS},updated_at) "
                    "VALUES(%s,%s,%s,%s,%s,'2026-02-01Z')", (account, year, *values))
    return admin["id"]


async def _rows(pool, query):
    async with pool.connection() as conn:
        return await (await conn.execute(query)).fetchall()


async def _rates(pool):
    return {row[:2]: row[2:] for row in await _rows(
        pool, f"SELECT account_id,year,{RATE_COLUMNS},updated_at FROM mileage_rates")}


def _with_schema_51(tmp_path, monkeypatch, check):
    async def run():
        pool = make_pool(TEST_DB)
        await pool.open(wait=True)
        try:
            await check(pool, await _schema_51(pool, tmp_path, monkeypatch))
        finally:
            await pool.close()

    asyncio.run(run())


def test_052_corrects_only_flat_2026_rates(tmp_path, monkeypatch):
    async def check(pool, admin):
        before = await _rates(pool)
        usage = await _rows(pool, "SELECT * FROM account_usage ORDER BY account_id")
        async with pool.connection() as conn:
            await conn.execute("""
                CREATE TABLE correction_runs(ran int);
                CREATE FUNCTION count_correction() RETURNS trigger LANGUAGE plpgsql AS
                    $$ BEGIN INSERT INTO correction_runs VALUES (1); RETURN NULL; END $$;
                CREATE TRIGGER count_correction AFTER UPDATE ON reference_mileage_rates
                    FOR EACH STATEMENT EXECUTE FUNCTION count_correction();
            """)
        other = make_pool(TEST_DB)
        await other.open(wait=True)
        try:
            # Two candidates starting together apply it once.
            await asyncio.gather(run_historical_migrations(pool), run_historical_migrations(other))
        finally:
            await other.close()
        assert await _rows(pool, "SELECT count(*) FROM correction_runs") == [(1,)]
        async with pool.connection() as conn:
            await conn.execute(
                "DROP TRIGGER count_correction ON reference_mileage_rates; "
                "DROP FUNCTION count_correction(); DROP TABLE correction_runs")
        after = await _rates(pool)

        assert after.keys() == before.keys()
        for account, (_, _, _, expected) in ACCOUNTS.items():
            if expected is not None:
                assert after[account, 2026][:3] == expected, account
        corrected = {(account, 2026) for account in CORRECTED | {admin}}
        assert after[admin, 2026][:3] == SPLIT
        for key in before:
            if key in corrected:
                assert after[key][3] > before[key][3]
            else:
                assert after[key] == before[key], key

        assert await _rows(pool, "SELECT * FROM account_usage ORDER BY account_id") == usage
        assert await _rows(
            pool, f"SELECT year,{RATE_COLUMNS} FROM reference_mileage_rates ORDER BY year"
        ) == [(2025, Decimal("0.7000"), None, None), (2026, *SPLIT)]
        # Validates the role contract; an upgrade never provisions again.
        await prepare_application_roles(TEST_DB)

    _with_schema_51(tmp_path, monkeypatch, check)


def test_a_flat_rate_saved_after_052_survives_later_startups(tmp_path, monkeypatch):
    async def check(pool, admin):
        await run_historical_migrations(pool)
        async with pool.connection() as conn:
            await conn.execute(
                "UPDATE mileage_rates SET rate_h2_per_mi=NULL,h2_start_month=NULL "
                "WHERE account_id=%s AND year=2026", (admin,))
        await run_migrations(pool)
        assert (await _rates(pool))[admin, 2026][:3] == FLAT

    _with_schema_51(tmp_path, monkeypatch, check)


def test_an_account_invited_after_the_upgrade_gets_the_corrected_rate(tmp_path, monkeypatch):
    async def check(pool, admin):
        await run_historical_migrations(pool)
        await prepare_application_roles(TEST_DB)
        async with provisioned_role_pools(pool) as pools, pools.control.connection() as conn:
            actor = {"id": admin, "auth_version": 1, "is_admin": True, "is_enabled": True}
            token = await issue_invitation(conn, actor, "guest@example.invalid")
            member = await redeem_invitation(conn, token, "good-password")
        rates = await _rates(pool)
        assert {year: row[:3] for (account, year), row in rates.items() if account == member} == {
            2025: (Decimal("0.7000"), None, None), 2026: SPLIT}

    _with_schema_51(tmp_path, monkeypatch, check)


def test_an_upgraded_account_imports_an_older_flat_rate_as_written(tmp_path, monkeypatch):
    bundle, issues = normalize_bundle({
        "format": "odograph-portable", "format_version": 3, "schema_version": 51,
        "exported_at": "2026-12-20T00:00:00+00:00",
        "vehicles": [{"$id": 1, "name": "Car", "make": None, "model": None, "plate": None,
                      "is_default": True, "active": True}],
        "places": [], "tag_rules": [], "trips": [], "expenses": [], "odometer_readings": [],
        "mileage_rates": [{"year": 2026, "rate_per_mi": 0.725, "rate_h2_per_mi": None,
                           "h2_start_month": None}],
        "settings": {"auto_assign_default_vehicle": False, "display_tz": "UTC"},
    })
    assert issues == []

    async def check(pool, admin):
        await run_historical_migrations(pool)
        assert (await _rates(pool))[admin, 2026][:3] == SPLIT
        await prepare_application_roles(TEST_DB)
        async with provisioned_role_pools(pool) as pools:
            bound = AccountPool(pools.runtime, AccountPrincipal(admin, True, 1))
            async with bound.connection() as conn:
                await importer._apply_import(conn, bundle)
        rates = await _rates(pool)
        assert {year: row[:3] for (account, year), row in rates.items() if account == admin} == {2026: FLAT}

    _with_schema_51(tmp_path, monkeypatch, check)
