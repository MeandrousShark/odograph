"""Startup and maintenance commands refuse a database this release does not support.

Set TEST_DATABASE_URL only to a throwaway Postgres/PostGIS instance. Each case
restores the schema_migrations rows and removes the objects it adds, even on
failure.
"""
from __future__ import annotations

import asyncio
import io
import os
import shutil
import subprocess
import sys
import traceback
from pathlib import Path

import pytest

import app.application_roles as application_roles
import app.main as main_module
import app.manage_account as manage_account
import app.reprocess_detector as reprocess_detector
import app.resnap as resnap
from app.db import (
    MIGRATIONS_DIR, SCHEMA_FLOOR, SchemaDamagedError, SchemaTooNewError, SchemaTooOldError,
    SchemaUnversionedError, known_migrations, make_pool, newest_migration_version,
)
from conftest import run_migrations, reset_db

TEST_DB = os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not TEST_DB, reason="requires disposable PostGIS")

NEWEST = newest_migration_version(sorted(MIGRATIONS_DIR.glob("*.sql")))
MARKER_TABLE = "schema_ceiling_marker"

# The statement that makes a migrated database unsupported, its refusal, and
# the versions the refused database still records.
REFUSED = {
    "newer": (f"INSERT INTO schema_migrations (version) VALUES ({NEWEST + 1})",
              SchemaTooNewError(NEWEST + 1, NEWEST), [*sorted(known_migrations()), NEWEST + 1]),
    "too-old": (f"DELETE FROM schema_migrations WHERE version >= {SCHEMA_FLOOR}",
                SchemaTooOldError(SCHEMA_FLOOR - 1), [*range(1, SCHEMA_FLOOR)]),
    "damaged": ("DELETE FROM schema_migrations WHERE version = 30",
                SchemaDamagedError(30), [v for v in sorted(known_migrations()) if v != 30]),
    "empty-ledger": ("DELETE FROM schema_migrations", SchemaUnversionedError(), []),
    "no-ledger": ("ALTER TABLE schema_migrations RENAME TO schema_migrations_hidden",
                  SchemaUnversionedError(), []),
    # As another framework keeps it.
    "text-ledger": ("ALTER TABLE schema_migrations RENAME TO schema_migrations_hidden;"
                    "CREATE TABLE schema_migrations (version varchar PRIMARY KEY);"
                    "INSERT INTO schema_migrations VALUES ('1'), ('20260101000000')",
                    SchemaUnversionedError(), []),
}


async def _state(conn):
    cur = await conn.execute("SELECT array_agg(version ORDER BY version) FROM schema_migrations")
    versions = (await cur.fetchone())[0]
    cur = await conn.execute("SELECT to_regclass(%s) IS NOT NULL", (f"public.{MARKER_TABLE}",))
    return versions, (await cur.fetchone())[0]


async def _cleanup(conn):
    cur = await conn.execute("SELECT to_regclass('public.schema_migrations_hidden') IS NOT NULL")
    if (await cur.fetchone())[0]:
        await conn.execute("DROP TABLE IF EXISTS schema_migrations")
        await conn.execute("ALTER TABLE schema_migrations_hidden RENAME TO schema_migrations")
    await conn.execute("DELETE FROM schema_migrations WHERE version <> ALL(%s)", (list(known_migrations()),))
    await conn.execute(
        "INSERT INTO schema_migrations (version) SELECT unnest(%s::int[]) ON CONFLICT DO NOTHING",
        (list(known_migrations()),))
    await conn.execute(f"DROP TABLE IF EXISTS public.{MARKER_TABLE}")


def _scenario(action):
    async def run():
        pool = make_pool(TEST_DB)
        await pool.open(wait=True)
        try:
            await reset_db(pool)
            try:
                await action(pool)
            finally:
                async with pool.connection() as conn:
                    await _cleanup(conn)
        finally:
            await pool.close()
    asyncio.run(run())


def _scenario_with_shipped_cleanup(action, monkeypatch):
    """Clean up by the shipped migrations, not by a directory the case patched."""
    async def run(pool):
        try:
            await action(pool)
        finally:
            monkeypatch.undo()
    _scenario(run)


def _migrations_with_extra(tmp_path, version):
    for path in MIGRATIONS_DIR.glob("*.sql"):
        shutil.copy(path, tmp_path / path.name)
    (tmp_path / f"{version:03d}_ceiling_marker.sql").write_text(
        f"CREATE TABLE public.{MARKER_TABLE} (id int);")
    return tmp_path


def test_equal_schema_migrates_as_before():
    async def action(pool):
        async with pool.connection() as conn:
            before = await _state(conn)
        await run_migrations(pool)
        async with pool.connection() as conn:
            after = await _state(conn)
        assert before == after
        assert after[0][-1] == NEWEST
    _scenario(action)


def test_older_schema_applies_pending_migrations(tmp_path, monkeypatch):
    import app.db as db_module
    monkeypatch.setattr(db_module, "MIGRATIONS_DIR", _migrations_with_extra(tmp_path, NEWEST + 1))

    async def action(pool):
        await run_migrations(pool)
        async with pool.connection() as conn:
            versions, marker = await _state(conn)
        assert versions[-1] == NEWEST + 1
        assert marker
    _scenario_with_shipped_cleanup(action, monkeypatch)


def test_newer_schema_refuses_and_changes_nothing():
    async def action(pool):
        async with pool.connection() as conn:
            await conn.execute("INSERT INTO schema_migrations (version) VALUES (%s)", (NEWEST + 1,))
            before = await _state(conn)
        with pytest.raises(SchemaTooNewError) as failure:
            await run_migrations(pool)
        message = str(failure.value)
        assert f"database schema version {NEWEST + 1} is newer" in message
        assert f"newest migration {NEWEST}," in message
        assert "docs/upgrading.md, Rollback" in message
        rendered = "".join(traceback.format_exception(failure.value))
        for secret in ("postgresql://", "password"):
            assert secret not in rendered
        async with pool.connection() as conn:
            assert await _state(conn) == before
    _scenario(action)


def test_newer_schema_refuses_before_applying_a_pending_migration(tmp_path, monkeypatch):
    import app.db as db_module
    monkeypatch.setattr(db_module, "MIGRATIONS_DIR", _migrations_with_extra(tmp_path, NEWEST + 1))

    async def action(pool):
        async with pool.connection() as conn:
            await conn.execute("INSERT INTO schema_migrations (version) VALUES (%s)", (NEWEST + 2,))
            before = await _state(conn)
        with pytest.raises(SchemaTooNewError) as failure:
            await run_migrations(pool)
        assert (failure.value.stored, failure.value.newest) == (NEWEST + 2, NEWEST + 1)
        async with pool.connection() as conn:
            after = await _state(conn)
        assert after == before
        assert NEWEST + 1 not in after[0] and not after[1]
    _scenario_with_shipped_cleanup(action, monkeypatch)


def test_a_migration_unknown_beside_a_later_known_one_refuses(tmp_path, monkeypatch):
    import app.db as db_module
    unknown, known = NEWEST + 1, NEWEST + 2
    monkeypatch.setattr(db_module, "MIGRATIONS_DIR", _migrations_with_extra(tmp_path, known))

    async def action(pool):
        async with pool.connection() as conn:
            await conn.execute("INSERT INTO schema_migrations (version) VALUES (%s)", (unknown,))
            before = await _state(conn)
        with pytest.raises(SchemaTooNewError) as failure:
            await run_migrations(pool)
        assert (failure.value.stored, failure.value.newest) == (unknown, known)
        assert f"has migration {unknown}, which this image does not know" in str(failure.value)
        async with pool.connection() as conn:
            assert await _state(conn) == before
    _scenario_with_shipped_cleanup(action, monkeypatch)


def test_startup_refuses_before_the_role_contract(monkeypatch):
    from app.config import Config
    from app.main import create_app
    monkeypatch.setenv("DATABASE_URL", TEST_DB)
    monkeypatch.setenv("SESSION_SECRET", "disposable-session-secret-long-enough-for-config")
    monkeypatch.setenv("DEV_NO_AUTH", "0")
    for name in ("OSRM_URL", "GEOCODE_API_KEY", "GEOCODE_PROVIDER", "NTFY_URL", "SMTP_HOST",
                 "OIDC_ISSUER", "OIDC_CLIENT_ID", "OIDC_CLIENT_SECRET"):
        monkeypatch.delenv(name, raising=False)

    async def role_step_reached(conn):
        raise AssertionError("startup reached the role contract")

    def role_pools_reached(*args, **kwargs):
        raise AssertionError("startup reached the role contract")

    async def action(pool):
        # A newer release's new table would fail the role contract with an
        # unrelated relation-set error if startup reached it.
        app = create_app(Config.from_env())
        monkeypatch.setattr(main_module, "open_role_pools", role_pools_reached)
        monkeypatch.setattr(application_roles, "_has_role_state", role_step_reached)
        for statement, error, _ in REFUSED.values():
            async with pool.connection() as conn:
                await conn.execute(statement)
                await conn.execute(f"CREATE TABLE public.{MARKER_TABLE} (id int)")
                before = await _snapshot(conn)
            with pytest.raises(type(error)) as failure:
                async with app.router.lifespan_context(app):
                    pass
            assert str(failure.value) == str(error)
            async with pool.connection() as conn:
                assert await _snapshot(conn) == before
                await _cleanup(conn)
    _scenario(action)


REPO_ROOT = Path(__file__).resolve().parents[1]


async def _snapshot(conn):
    """Everything a refused start or maintenance command could have changed."""
    ledger = None
    cur = await conn.execute("SELECT to_regclass('public.schema_migrations') IS NOT NULL")
    if (await cur.fetchone())[0]:
        cur = await conn.execute("SELECT version FROM schema_migrations ORDER BY version")
        ledger = await cur.fetchall()
    cur = await conn.execute(
        "SELECT (SELECT array_agg(relname ORDER BY relname) FROM pg_class "
        " WHERE relnamespace = 'public'::regnamespace),"
        "(SELECT md5(string_agg(rolname || COALESCE(rolpassword, ''), ',' ORDER BY rolname)) "
        " FROM pg_authid WHERE rolname LIKE 'odograph%%'),"
        "(SELECT md5(row(m.*)::text) FROM odograph_service.managed_role_state m),"
        "(SELECT md5(COALESCE(string_agg(row(a.*)::text, ',' ORDER BY a.id), '')) FROM accounts a),"
        "(SELECT md5(COALESCE(string_agg(row(t.*)::text, ',' ORDER BY t.id), '')) FROM trips t)")
    return ledger, await cur.fetchone()


def _refused_cli(run):
    """For every refusal, make the database unsupported, run a command and
    prove no change. One case covers them all, since only the ledger differs."""
    async def action(pool):
        for statement, error, applied in REFUSED.values():
            async with pool.connection() as conn:
                await conn.execute(statement)
                before = await _snapshot(conn)
            await asyncio.to_thread(run, error, applied)
            async with pool.connection() as conn:
                assert await _snapshot(conn) == before
                await _cleanup(conn)
    _scenario(action)


def _command_env():
    env = {**os.environ, "DATABASE_URL": TEST_DB, "SESSION_SECRET": "test-session-secret-long-enough-for-config"}
    for key in ("OSRM_URL", "GEOCODE_API_KEY", "GEOCODE_PROVIDER", "NTFY_URL", "NTFY_TOPIC", "SMTP_HOST"):
        env.pop(key, None)
    return env


def test_role_verify_command_refuses():
    def run(error, applied):
        result = subprocess.run(
            [sys.executable, "-m", "app.application_roles", "verify"],
            cwd=REPO_ROOT, env=_command_env(), capture_output=True, text=True, timeout=60)
        assert result.returncode == 1
        assert result.stderr == f"{error}\n"
    _refused_cli(run)


def test_finalize_restore_refuses_before_role_work(monkeypatch, capsys):
    monkeypatch.setenv("DATABASE_URL", TEST_DB)
    monkeypatch.setattr(sys, "argv", ["app.application_roles", "finalize-restore"])

    def run(error, applied):
        with pytest.raises(SystemExit) as exit_info:
            application_roles.main()
        assert exit_info.value.code == 1
        assert capsys.readouterr().err == f"{error}\n"
    _refused_cli(run)


def test_prepare_application_roles_refuses_a_newer_schema_with_a_new_table():
    async def action(pool):
        async with pool.connection() as conn:
            await conn.execute("INSERT INTO schema_migrations (version) VALUES (%s)", (NEWEST + 1,))
            await conn.execute(f"CREATE TABLE public.{MARKER_TABLE} (id int)")
        with pytest.raises(SchemaTooNewError):
            await application_roles.prepare_application_roles(TEST_DB)
        with pytest.raises(SchemaTooNewError):
            await application_roles.finalize_application_restore(TEST_DB)
    _scenario(action)


@pytest.mark.parametrize("argv,stdin", [
    (["list-accounts"], ""),
    (["create-admin"], "admin@example.com\nfirst strong password\nfirst strong password\n"),
    (["reset-password", "1"], "another strong password\nanother strong password\n"),
])
def test_manage_account_refuses(monkeypatch, capsys, argv, stdin):
    monkeypatch.setenv("DATABASE_URL", TEST_DB)

    def run(error, applied):
        monkeypatch.setattr("sys.stdin", io.StringIO(stdin))
        assert manage_account.main(argv) == 1
        captured = capsys.readouterr()
        assert captured.err.endswith(f"error: {error}\n")
        assert "ID\tLOGIN EMAIL" not in captured.out
    _refused_cli(run)


@pytest.mark.parametrize("command,argv", [
    (reprocess_detector, ["--account", "1"]),
    (resnap, ["--account", "1", "--device", "1"]),
    (resnap, ["--account", "1", "--declined"]),
], ids=["reprocess", "resnap", "resnap-declined"])
def test_reprocess_and_resnap_refuse(monkeypatch, capsys, command, argv):
    for key, value in _command_env().items():
        monkeypatch.setenv(key, value)
    for key in ("OSRM_URL", "GEOCODE_API_KEY", "GEOCODE_PROVIDER", "NTFY_URL", "NTFY_TOPIC", "SMTP_HOST"):
        monkeypatch.delenv(key, raising=False)

    def run(error, applied):
        assert command.main(argv) == 1
        assert capsys.readouterr().err == f"error: {error}\n"
    _refused_cli(run)


def test_diagnose_reports_a_refused_schema_as_a_finding():
    def run(error, applied):
        result = subprocess.run(
            [sys.executable, "-m", "app.diagnose"],
            cwd=REPO_ROOT, env=_command_env(), capture_output=True, text=True, timeout=60)
        assert result.returncode == 0, result.stderr
        assert f"database: FAILED ({type(error).__name__})" in result.stdout
        assert f"migrations: {error.status}\n" in result.stdout
        assert f"  applied: {applied}\n" in result.stdout
        assert result.stderr.endswith(f"error: {error}\n")
    _refused_cli(run)
