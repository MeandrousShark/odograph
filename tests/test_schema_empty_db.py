"""An empty database becomes a new install, and anything else is refused.

Set TEST_DATABASE_URL only to a throwaway Postgres/PostGIS instance -- the
target database's public schema is dropped and recreated.
"""
from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from pathlib import Path

import pytest

import app.db as db_module
from app.config import Config
from app.db import (
    SchemaDamagedError, SchemaTooOldError, SchemaUnversionedError, known_migrations, make_pool,
    read_ledger, run_migrations,
)
from app.main import create_app
from conftest import drop_and_recreate_schema

TEST_DB = os.environ.get("TEST_DATABASE_URL")
pytestmark = [
    pytest.mark.skipif(not TEST_DB, reason="requires disposable PostGIS"),
    pytest.mark.usefixtures("restores_test_schema_after_module"),
]
REPO_ROOT = Path(__file__).resolve().parents[1]
UNSET = ("OSRM_URL", "GEOCODE_API_KEY", "GEOCODE_PROVIDER", "NTFY_URL", "NTFY_TOPIC", "SMTP_HOST",
         "OIDC_ISSUER", "OIDC_CLIENT_ID", "OIDC_CLIENT_SECRET")
RELATIONS_SQL = (
    "SELECT n.nspname, c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
    "WHERE n.nspname NOT LIKE 'pg\\_%' AND n.nspname <> 'information_schema' ORDER BY 1, 2"
)


def _with_database(setup, action):
    async def run():
        pool = make_pool(TEST_DB)
        await pool.open(wait=True)
        try:
            await drop_and_recreate_schema(pool)
            async with pool.connection() as conn:
                await conn.execute(setup)
            await action(pool)
        finally:
            async with pool.connection() as conn:
                await conn.execute("DROP SCHEMA IF EXISTS unrelated CASCADE")
            await pool.close()
    asyncio.run(run())


async def _relations(pool):
    async with pool.connection() as conn:
        return await (await conn.execute(RELATIONS_SQL)).fetchall()


@pytest.mark.parametrize("setup", ["SELECT 1", "CREATE EXTENSION postgis"], ids=["bare", "postgis-installed"])
def test_an_empty_database_starts_as_a_new_install(monkeypatch, setup):
    monkeypatch.setenv("DATABASE_URL", TEST_DB)
    monkeypatch.setenv("SESSION_SECRET", "disposable-session-secret-long-enough-for-config")
    monkeypatch.setenv("DEV_NO_AUTH", "0")
    for name in UNSET:
        monkeypatch.delenv(name, raising=False)

    async def action(pool):
        app = create_app(Config.from_env())
        async with app.router.lifespan_context(app):
            pass
        async with pool.connection() as conn:
            cur = await conn.execute("SELECT version FROM schema_migrations")
            assert {row[0] for row in await cur.fetchall()} == known_migrations()

    _with_database(setup, action)


@pytest.mark.parametrize("setup", [
    "CREATE TABLE public.unrelated (id int)",
    "CREATE VIEW public.unrelated AS SELECT 1 AS id",
    "CREATE SEQUENCE public.unrelated",
    "CREATE SCHEMA unrelated; CREATE TABLE unrelated.things (id int)",
    "CREATE EXTENSION postgis; CREATE TABLE public.unrelated (id int)",
    "CREATE TABLE public.schema_migrations (version int PRIMARY KEY, applied_at timestamptz)",
], ids=["table", "view", "sequence", "other-schema", "beside-postgis", "empty-ledger"])
def test_a_database_with_something_else_in_it_is_refused_unchanged(setup):
    async def action(pool):
        before = await _relations(pool)
        with pytest.raises(SchemaUnversionedError):
            await run_migrations(pool)
        assert await _relations(pool) == before

    _with_database(setup, action)


class _CommitAfter:
    """A connection on which another session commits after the nth statement."""

    def __init__(self, conn, statements, commit):
        self.conn, self.left, self.commit = conn, statements, commit

    async def execute(self, *args):
        result = await self.conn.execute(*args)
        self.left -= 1
        if self.left == 0:
            await self.commit()
        return result


def test_a_first_start_that_commits_between_the_reads_is_never_unversioned():
    async def action(pool):
        async def commit():
            # A first start and a restore each commit everything at once.
            async with pool.connection() as conn:
                await conn.execute(
                    "CREATE TABLE trips (id int);"
                    "CREATE TABLE schema_migrations (version int PRIMARY KEY, applied_at timestamptz);"
                    "INSERT INTO schema_migrations (version) SELECT generate_series(1, 52)")

        seen = []
        for statements in (1, 2):
            async with pool.connection() as reader:
                seen.append(await read_ledger(_CommitAfter(reader, statements, commit)))
            async with pool.connection() as conn:
                await conn.execute("DROP TABLE trips, schema_migrations")
        assert seen == [set(range(1, 53)), None]

    _with_database("SELECT 1", action)


def test_tables_committed_after_the_first_check_are_checked_before_migrating(monkeypatch):
    check = db_module.check_database_schema

    async def action(pool):
        for ledger, refusal in (("generate_series(1, 51)", SchemaTooOldError),
                                ("generate_series(2, 52)", SchemaDamagedError)):
            async def check_then_another_session_commits(conn, ledger=ledger):
                await check(conn)
                async with pool.connection() as other:
                    await other.execute(
                        "CREATE TABLE trips (id int); INSERT INTO trips VALUES (1);"
                        "CREATE TABLE schema_migrations (version int PRIMARY KEY);"
                        f"INSERT INTO schema_migrations SELECT {ledger}")

            monkeypatch.setattr(db_module, "check_database_schema", check_then_another_session_commits)
            with pytest.raises(refusal):
                await run_migrations(pool)
            async with pool.connection() as conn:
                cur = await conn.execute(f"SELECT version FROM schema_migrations EXCEPT SELECT {ledger}")
                assert await cur.fetchall() == []
                assert await (await conn.execute("SELECT id FROM trips")).fetchall() == [(1,)]
                assert {name for _, name in await _relations(pool)} == {
                    "trips", "schema_migrations", "schema_migrations_pkey"}
                await conn.execute("DROP TABLE trips, schema_migrations")

    _with_database("SELECT 1", action)


@pytest.mark.parametrize("command,code,stdout,stderr", [
    (["app.application_roles", "verify"], 1, "", "application database setup failed\n"),
    (["app.application_roles", "finalize-restore"], 1, "", "application database setup failed\n"),
    (["app.manage_account", "list-accounts"], 1, "", "error: account operation failed\n"),
    (["app.reprocess_detector", "--account", "1"], 1, "",
     "error: detector reprocess failed (RoleSetupError)\n"),
    (["app.resnap", "--account", "1", "--device", "1"], 1, "", "error: resnap failed (RoleSetupError)\n"),
    (["app.diagnose"], 0, "database: FAILED (RoleSetupError)", ""),
], ids=["verify", "finalize-restore", "manage-account", "reprocess", "resnap", "diagnose"])
def test_commands_do_not_create_a_database(command, code, stdout, stderr):
    env = {**os.environ, "DATABASE_URL": TEST_DB,
           "SESSION_SECRET": "test-session-secret-long-enough-for-config"}
    for name in UNSET:
        env.pop(name, None)

    async def action(pool):
        before = await _relations(pool)
        result = await asyncio.to_thread(
            subprocess.run, [sys.executable, "-m", *command],
            cwd=REPO_ROOT, env=env, capture_output=True, text=True, timeout=50)
        assert result.returncode == code
        assert stdout in result.stdout
        assert result.stderr.endswith(stderr)
        if command == ["app.diagnose"]:
            assert "migrations: unknown\n" in result.stdout
            assert "error:" not in result.stderr
        assert await _relations(pool) == before

    _with_database("SELECT 1", action)
