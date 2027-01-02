"""Migration 052 and real archives: one taken before it is corrected by the
next startup, and one taken after it keeps a rate changed since."""
from __future__ import annotations

import asyncio
import shutil
from decimal import Decimal

import psycopg
import pytest

import app.db as db_module
from app.accounts import create_admin
from app.application_roles import (
    finalize_application_restore, prepare_application_restore, prepare_application_roles,
)
from app.db import MIGRATIONS_DIR, make_pool
from conftest import run_migrations
from tests.historical_schema import (
    finalize_historical_restore, prepare_historical_roles, run_historical_migrations,
)
from tests.test_account_context_archive import (
    _Clusters, _assert_pg16_clients, _dump_archive, _restore_archive,
)

pytestmark = pytest.mark.ops

FLAT = (Decimal("0.7250"), None, None)
SPLIT = (Decimal("0.7250"), Decimal("0.7600"), 7)


async def _migrate(database_url, *, create=False, historical=True):
    pool = make_pool(database_url)
    await pool.open(wait=True)
    try:
        if historical:
            await run_historical_migrations(pool)
            await prepare_historical_roles(database_url)
        else:
            await run_migrations(pool)
            await prepare_application_roles(database_url)
        if create:
            async with pool.connection() as conn:
                await create_admin(conn, "owner@example.invalid", "unused-test-hash")
    finally:
        await pool.close()


def _rate(database_url):
    with psycopg.connect(database_url) as conn:
        return conn.execute(
            "SELECT rate_per_mi,rate_h2_per_mi,h2_start_month FROM mileage_rates WHERE year=2026"
        ).fetchone()


def _dump(cluster, archive):
    result = _dump_archive(cluster, user="mileage", password="testpw", archive=archive)
    assert result.returncode == 0, result.stderr.decode(errors="replace")


def _restore(cluster, archive, *, historical):
    with psycopg.connect(cluster.database_url) as conn:
        conn.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public")
    asyncio.run(prepare_application_restore(cluster.database_url))
    result = _restore_archive(cluster, archive)
    assert result.returncode == 0, result.stderr.decode(errors="replace")
    finalize = finalize_historical_restore if historical else finalize_application_restore
    asyncio.run(finalize(cluster.database_url))


def test_archives_from_before_and_after_the_rate_correction(tmp_path, monkeypatch):
    through_051 = tmp_path / "through_051"
    through_051.mkdir()
    for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
        if int(path.name.split("_", 1)[0]) <= 51:
            shutil.copy(path, through_051 / path.name)
    clusters = _Clusters()
    try:
        source, before_target, after_target = clusters.start_many(3)
        _assert_pg16_clients(source)
        with monkeypatch.context() as patch:
            patch.setattr(db_module, "MIGRATIONS_DIR", through_051)
            asyncio.run(_migrate(source.database_url, create=True))
        assert _rate(source.database_url) == FLAT
        _dump(source, tmp_path / "before.dump")

        asyncio.run(_migrate(source.database_url))
        assert _rate(source.database_url) == SPLIT
        with psycopg.connect(source.database_url) as conn:
            conn.execute(
                "UPDATE mileage_rates SET rate_h2_per_mi=NULL,h2_start_month=NULL WHERE year=2026")
        _dump(source, tmp_path / "after.dump")

        for target, archive, expected, historical in (
            (before_target, "before.dump", SPLIT, True), (after_target, "after.dump", FLAT, False),
        ):
            _restore(target, tmp_path / archive, historical=historical)
            assert _rate(target.database_url) == FLAT
            asyncio.run(_migrate(target.database_url, historical=historical))
            assert _rate(target.database_url) == expected
    finally:
        clusters.close()
