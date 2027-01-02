"""Migration 027 deletes stored OwnTracks configuration dumps, nothing else.

Releases before the ingest allowlist stored every authenticated payload in
raw_messages, including "dump" and "configuration" messages that carry the
tracker's username, password and URL.
"""
from __future__ import annotations

import asyncio
import os
import shutil

import pytest
from psycopg.types.json import Jsonb

import app.db as db_module
from app.db import MIGRATIONS_DIR, make_pool
from conftest import run_migrations, LATEST_SCHEMA_VERSION, drop_and_recreate_schema
from tests.historical_schema import run_historical_migrations

TEST_DB = os.environ.get("TEST_DATABASE_URL")
pytestmark = [pytest.mark.skipif(not TEST_DB, reason="requires disposable PostGIS"),
              pytest.mark.usefixtures("restores_test_schema_after_module")]
SQL_DIR = MIGRATIONS_DIR.parent / "scripts" / "sql"

KEPT = [
    {"_type": "location", "lat": 35.0, "lon": 139.0, "tst": 1_790_000_000},
    {"_type": "transition", "event": "enter", "desc": "Office"},
    {"_type": "waypoint", "desc": "Office", "rad": 50},
    {"_type": "waypoints", "waypoints": []},
    {"_type": "cmd", "action": "reportLocation"},
    {"_type": 7},
    {"lat": 35.0, "lon": 139.0},
]
DELETED = [
    {"_type": "dump", "configuration": {"username": "u", "password": "p", "url": "https://example.invalid"}},
    {"_type": "configuration", "username": "u", "password": "p"},
]


async def _migrate_through_026_with_messages(pool, tmp_path, monkeypatch):
    through_026 = tmp_path / "through_026"
    through_026.mkdir()
    for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
        if int(path.name.split("_", 1)[0]) <= 26:
            shutil.copy(path, through_026 / path.name)
    await drop_and_recreate_schema(pool)
    monkeypatch.setattr(db_module, "MIGRATIONS_DIR", through_026)
    await run_migrations(pool)
    monkeypatch.setattr(db_module, "MIGRATIONS_DIR", MIGRATIONS_DIR)
    async with pool.connection() as conn:
        await conn.execute((SQL_DIR / "account_bootstrap.sql").read_text())
        # The bootstrap function itself, not create_admin: its account read
        # selects current-schema columns that a schema-26 database lacks.
        cur = await conn.execute(
            "SELECT public.bootstrap_first_account(%s, %s, %s)",
            ("owner@example.invalid", "unused-test-hash", "UTC"))
        account_id = (await cur.fetchone())[0]
        for payload in KEPT + DELETED:
            await conn.execute(
                "INSERT INTO raw_messages(account_id, payload) VALUES (%s, %s)",
                (account_id, Jsonb(payload)))
        cur = await conn.execute("SELECT id, payload FROM raw_messages ORDER BY id")
        return await cur.fetchall()


def test_027_deletes_only_dump_and_configuration_rows(tmp_path, monkeypatch):
    async def run():
        pool = make_pool(TEST_DB)
        await pool.open(wait=True)
        try:
            before = await _migrate_through_026_with_messages(pool, tmp_path, monkeypatch)
            await run_historical_migrations(pool)
            await run_migrations(pool)
            async with pool.connection() as conn:
                cur = await conn.execute("SELECT id, payload FROM raw_messages ORDER BY id")
                after = await cur.fetchall()
                cur = await conn.execute("SELECT max(version) FROM schema_migrations")
                assert (await cur.fetchone())[0] == LATEST_SCHEMA_VERSION
        finally:
            await pool.close()
        assert after == [row for row in before if row[1] in KEPT]
        assert [row[1] for row in after] == KEPT

    asyncio.run(run())
