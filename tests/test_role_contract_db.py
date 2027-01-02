"""The role contract on real catalogs: what setup grants, refuses and undoes."""
from __future__ import annotations

import asyncio
import os
import shutil

import pytest
from psycopg import errors, sql

import app.application_roles as roles
import app.db as db_module
from app.account_context import CONTROL_ROLE, RUNTIME_ROLE
from app.accounts import create_admin
from app.application_roles import (
    application_role_pools, finalize_application_restore, prepare_application_roles, validate_application_contract,
)
from app.contract_check import ContractCheckWorker
from app.db import MIGRATIONS_DIR, SCHEMA_FLOOR, SchemaPendingError, make_pool
from app.role_setup import RoleSetupError
from app import process_retention
from conftest import LATEST_SCHEMA_VERSION, drop_and_recreate_schema
from tests.historical_schema import prepare_historical_roles, run_historical_migrations
from tests.role_catalog import RIGHTS, capture, differences

TEST_DB = os.environ.get("TEST_DATABASE_URL")
pytestmark = [
    pytest.mark.skipif(not TEST_DB, reason="requires disposable PostGIS"),
    pytest.mark.usefixtures("restores_test_schema_after_module"),
]

SUPERSEDED = "public.issue_member_invitation(bigint,text,text)"


def _run(callback):
    async def run():
        pool = make_pool(TEST_DB)
        await pool.open(wait=True)
        try:
            await drop_and_recreate_schema(pool)
            await callback(pool)
        finally:
            await pool.close()
    asyncio.run(run())


async def _schema_52(pool):
    """An installation as the last 1.x schema and its role setup left it."""
    await run_historical_migrations(pool)
    await prepare_historical_roles(TEST_DB)


async def _version(pool):
    async with pool.connection() as conn:
        return (await (await conn.execute("SELECT max(version) FROM schema_migrations")).fetchone())[0]


async def _execute(pool, *statements):
    async with pool.connection() as conn:
        for statement in statements:
            await conn.execute(statement)


def _next_migration(monkeypatch, tmp_path, text, number=LATEST_SCHEMA_VERSION + 1):
    target = tmp_path / "migrations"
    shutil.copytree(MIGRATIONS_DIR, target)
    (target / f"{number}_probe.sql").write_text(text)
    monkeypatch.setattr(db_module, "MIGRATIONS_DIR", target)


# ---- what setup leaves behind ----

def test_an_upgrade_from_1x_changes_no_right_but_the_superseded_function():
    async def check(pool):
        await _schema_52(pool)
        before = capture(TEST_DB)
        await prepare_application_roles(TEST_DB)
        changed = differences(before, capture(TEST_DB))
        # These are all the differences. A later change to a right of an
        # existing object adds its own rows here.
        assert set(changed) == {"functions", "function definitions"}
        for gone, new in changed.values():
            assert [row[0] for row in gone] == [SUPERSEDED] and new == []
        assert set(before) >= set(RIGHTS)
    _run(check)


def test_fresh_and_upgraded_databases_are_the_same():
    async def check(pool):
        await prepare_application_roles(TEST_DB)
        fresh = capture(TEST_DB)
        await drop_and_recreate_schema(pool)
        await _schema_52(pool)
        await prepare_application_roles(TEST_DB)
        assert differences(fresh, capture(TEST_DB)) == {}
        assert all(fresh[part] for part in ("policies", "functions", "function definitions", "triggers",
                                            "indexes", "constraints", "relations", "column grants"))
        # Applying the contract again, as a restore does, changes nothing.
        await finalize_application_restore(TEST_DB)
        assert differences(fresh, capture(TEST_DB)) == {}
    _run(check)


def test_a_restored_1x_archive_is_the_same_as_a_fresh_install():
    """A load without owners or privileges, which also opens every function."""
    async def check(pool):
        await prepare_application_roles(TEST_DB)
        fresh = capture(TEST_DB)
        await drop_and_recreate_schema(pool)
        await _schema_52(pool)
        async with pool.connection() as conn:
            for signature in (*roles.FUNCTIONS, SUPERSEDED):
                ident = sql.SQL(signature)
                await conn.execute(sql.SQL("ALTER FUNCTION {} OWNER TO CURRENT_USER").format(ident))
                await conn.execute(sql.SQL("REVOKE ALL ON FUNCTION {} FROM {}").format(
                    ident, sql.SQL(",").join(map(sql.Identifier, roles.ALL_ROLES))))
                await conn.execute(sql.SQL("GRANT EXECUTE ON FUNCTION {} TO PUBLIC").format(ident))
            for table in roles.TABLES:
                ident = sql.Identifier("public", table)
                await conn.execute(sql.SQL("ALTER TABLE {} OWNER TO CURRENT_USER").format(ident))
                await conn.execute(sql.SQL("REVOKE ALL ON {} FROM {}").format(
                    ident, sql.SQL(",").join(map(sql.Identifier, roles.ALL_ROLES))))
            assert await (await conn.execute(
                "SELECT has_function_privilege(%s,%s,'EXECUTE')", (RUNTIME_ROLE, SUPERSEDED))).fetchone() == (True,)
        await finalize_application_restore(TEST_DB)
        assert differences(fresh, capture(TEST_DB)) == {}
        assert await _version(pool) == LATEST_SCHEMA_VERSION
    _run(check)


# ---- drift on a start that migrates nothing ----

DRIFT = (
    ("CREATE TABLE public.stray (id int)", r"relation set: unexpected \['stray'\] missing \[\]"),
    ("CREATE VIEW public.stray AS SELECT 1 AS one", r"relation set: unexpected \['stray'\] missing \[\]"),
    ("DROP TABLE public.trip_warning_acks CASCADE", r"relation set: unexpected \[\] missing \['trip_warning_acks'\]"),
    ("ALTER TABLE public.trips OWNER TO odograph_control", r"relation ownership or RLS flags: \['trips'\]"),
    # Another owner's own rights are already foreign to the contract.
    ("ALTER TABLE public.trips OWNER TO CURRENT_USER", r"unexpected grant on \['trips'"),
    ("ALTER TABLE public.trips NO FORCE ROW LEVEL SECURITY", r"relation ownership or RLS flags: \['trips'\]"),
    ("ALTER TABLE public.oidc_attempts ENABLE ROW LEVEL SECURITY", r"RLS flags: \['oidc_attempts'\]"),
    ("ALTER POLICY account_isolation ON public.trips USING (true)", "policy set: trips.account_isolation"),
    ("ALTER POLICY account_isolation ON public.storage_grants USING (true)", "policy set: storage_grants"),
    ("CREATE POLICY stray ON public.trips TO odograph_runtime USING (true)", "unexpected .*'stray'"),
    ("DROP POLICY migration_writer ON public.raw_replay_receipts", "missing .*'migration_writer'"),
    ("GRANT SELECT ON public.api_grants TO odograph_runtime", "table privilege: odograph_runtime public.api_grants"),
    ("GRANT INSERT ON public.storage_grants TO odograph_runtime", "odograph_runtime public.storage_grants"),
    ("GRANT SELECT (secret_hash) ON public.ingest_credentials TO odograph_runtime", "'secret_hash', 'SELECT'"),
    ("REVOKE SELECT ON public.places FROM odograph_runtime", "odograph_runtime public.places"),
    ("GRANT SELECT ON public.trips TO PUBLIC", "unexpected grant on .*trips"),
    ("GRANT odograph_control TO odograph_runtime", "role membership"),
    ("ALTER FUNCTION public.list_member_invitations(bigint,bigint) SECURITY INVOKER",
     "function definition: public.list_member_invitations"),
    ("ALTER FUNCTION public.storage_charge_trips(public.trips) SECURITY DEFINER",
     "function definition: public.storage_charge_trips"),
    ("ALTER FUNCTION public.list_member_invitations(bigint,bigint) RESET search_path",
     "function definition: public.list_member_invitations"),
    ("ALTER FUNCTION public.list_member_invitations(bigint,bigint) SET search_path = public",
     "function definition: public.list_member_invitations"),
    ("GRANT EXECUTE ON FUNCTION public.list_member_invitations(bigint,bigint) TO odograph_runtime",
     "function privilege: odograph_runtime public.list_member_invitations"),
    ("GRANT EXECUTE ON FUNCTION public.list_member_invitations(bigint,bigint) TO odograph_migrate",
     "function privilege: odograph_migrate public.list_member_invitations"),
    ("GRANT EXECUTE ON FUNCTION public.list_member_invitations(bigint,bigint) TO PUBLIC",
     "unexpected grant on .*list_member_invitations"),
    ("CREATE FUNCTION public.stray() RETURNS int LANGUAGE sql SECURITY DEFINER AS 'SELECT 1'",
     r"extra security-definer function: \['stray\(\)'\]"),
)


def test_a_start_that_migrates_nothing_refuses_drift_and_repairs_none(monkeypatch):
    async def check(pool):
        state = await prepare_application_roles(TEST_DB)
        applied = []
        real = roles._apply_contract

        async def counted(conn):
            applied.append(True)
            await real(conn)

        monkeypatch.setattr(roles, "_apply_contract", counted)
        async with pool.connection() as conn:
            for statement, cause in DRIFT:
                with pytest.raises(RoleSetupError, match=cause):
                    async with conn.transaction(force_rollback=True):
                        await conn.execute(statement)
                        await roles.setup_database(conn)
            await validate_application_contract(conn, state)
        # And across connections, with the drift committed.
        await _execute(pool, "GRANT SELECT ON public.api_grants TO odograph_runtime")
        for _ in range(2):
            with pytest.raises(RoleSetupError, match="public.api_grants"):
                await prepare_application_roles(TEST_DB)
        await _execute(pool, "REVOKE SELECT ON public.api_grants FROM odograph_runtime")
        await prepare_application_roles(TEST_DB)
        assert applied == []
    _run(check)


def test_runtime_reads_no_secret_hash_and_no_service_table():
    async def check(pool):
        await prepare_application_roles(TEST_DB)
        async with application_role_pools(TEST_DB) as pools, pools.runtime.connection() as conn:
            for statement in ("SELECT secret_hash FROM public.ingest_credentials",
                              *(f"SELECT 1 FROM public.{table}" for table in roles.tables_of("service", "control"))):
                with pytest.raises(errors.InsufficientPrivilege):
                    async with conn.transaction():
                        await conn.execute(statement)
    _run(check)


# ---- upgrades ----

def test_an_upgrade_refuses_drift_on_a_known_table_before_it_migrates():
    async def check(pool):
        await _schema_52(pool)
        for statement, undo, cause in (
            ("GRANT SELECT ON public.api_grants TO odograph_runtime",
             "REVOKE SELECT ON public.api_grants FROM odograph_runtime", "odograph_runtime public.api_grants"),
            ("ALTER TABLE public.trips DISABLE ROW LEVEL SECURITY",
             "ALTER TABLE public.trips ENABLE ROW LEVEL SECURITY", r"RLS flags: \['trips'\]"),
            ("ALTER TABLE public.trips OWNER TO CURRENT_USER",
             "ALTER TABLE public.trips OWNER TO odograph_migrate", r"unexpected grant on \['trips'"),
            ("CREATE POLICY stray ON public.trips TO odograph_runtime USING (true)",
             "DROP POLICY stray ON public.trips", "policy set: unexpected"),
            ("ALTER ROLE odograph_runtime CREATEDB", "ALTER ROLE odograph_runtime NOCREATEDB", "role attributes"),
            ("GRANT SELECT ON public.points TO PUBLIC", "REVOKE ALL ON public.points FROM PUBLIC",
             "unexpected grant on .*points"),
        ):
            await _execute(pool, statement)
            try:
                with pytest.raises(RoleSetupError, match=cause):
                    await prepare_application_roles(TEST_DB)
                assert await _version(pool) == SCHEMA_FLOOR
            finally:
                await _execute(pool, undo)
        await prepare_application_roles(TEST_DB)
        assert await _version(pool) == LATEST_SCHEMA_VERSION
    _run(check)


def test_an_upgrade_accepts_a_table_that_a_pending_migration_adds_or_drops(monkeypatch, tmp_path):
    async def check(pool):
        await prepare_application_roles(TEST_DB)
        _next_migration(monkeypatch, tmp_path, "CREATE TABLE public.probe (account_id bigint NOT NULL);")
        monkeypatch.setitem(roles.TABLES, "probe", "reference")
        await prepare_application_roles(TEST_DB)
        async with pool.connection() as conn:
            assert await (await conn.execute(
                "SELECT pg_get_userbyid(relowner),has_table_privilege('odograph_runtime',oid,'SELECT'),"
                "has_table_privilege('odograph_runtime',oid,'INSERT') FROM pg_class "
                "WHERE oid='public.probe'::regclass")).fetchone() == ("odograph_migrate", True, False)
        # Now the same table is out of the registry, and its drop is pending.
        monkeypatch.delitem(roles.TABLES, "probe")
        number = LATEST_SCHEMA_VERSION + 2
        (db_module.MIGRATIONS_DIR / f"{number}_drop.sql").write_text("DROP TABLE public.probe;")
        await prepare_application_roles(TEST_DB)
        assert await _version(pool) == number
    _run(check)


def test_a_migration_may_change_a_tables_entry_on_purpose(monkeypatch, tmp_path):
    async def check(pool):
        await prepare_application_roles(TEST_DB)
        earlier = roles.table_entry("reference_mileage_rates")
        _next_migration(monkeypatch, tmp_path, "-- migration-class: additive\n")
        monkeypatch.setitem(roles.TABLES, "reference_mileage_rates", "control")
        with pytest.raises(RoleSetupError, match="table privilege: odograph_runtime public.reference_mileage_rates"):
            await prepare_application_roles(TEST_DB)
        monkeypatch.setattr(
            roles, "EARLIER_ENTRIES", ((LATEST_SCHEMA_VERSION + 1, "reference_mileage_rates", earlier),))
        await prepare_application_roles(TEST_DB)
        async with pool.connection() as conn:
            assert await (await conn.execute(
                "SELECT has_table_privilege('odograph_runtime','public.reference_mileage_rates','SELECT')"
            )).fetchone() == (False,)
    _run(check)


@pytest.mark.parametrize("text,cause", [
    ("CREATE TABLE public.probe (id int);", r"relation set: unexpected \['probe'\]"),
    ("DROP FUNCTION public.assert_import_account_exclusive(bigint,bigint);", "missing contract function"),
])
def test_a_migration_without_its_contract_is_undone(monkeypatch, tmp_path, text, cause):
    async def check(pool):
        await prepare_application_roles(TEST_DB)
        before = capture(TEST_DB)
        _next_migration(monkeypatch, tmp_path, text)
        with pytest.raises(RoleSetupError, match=cause):
            await prepare_application_roles(TEST_DB)
        assert await _version(pool) == LATEST_SCHEMA_VERSION
        assert differences(before, capture(TEST_DB)) == {}
    _run(check)


def test_a_failure_while_applying_the_contract_undoes_the_migrations(monkeypatch):
    async def check(pool):
        await _schema_52(pool)
        before = capture(TEST_DB)
        real = roles._apply_functions

        async def failing(conn):
            await real(conn)
            await conn.execute("SELECT 1/0")

        with monkeypatch.context() as patch:
            patch.setattr(roles, "_apply_functions", failing)
            with pytest.raises(RoleSetupError, match="^application database setup failed$"):
                await prepare_application_roles(TEST_DB)
            assert await _version(pool) == SCHEMA_FLOOR
            assert differences(before, capture(TEST_DB)) == {}

            # A new install is undone to the empty database it was.
            await drop_and_recreate_schema(pool)
            with pytest.raises(RoleSetupError, match="^application database setup failed$"):
                await prepare_application_roles(TEST_DB)
            async with pool.connection() as conn:
                assert await (await conn.execute(
                    "SELECT to_regclass('public.schema_migrations'),to_regnamespace('odograph_service')"
                )).fetchone() == (None, None)
        await prepare_application_roles(TEST_DB)
        assert await _version(pool) == LATEST_SCHEMA_VERSION
    _run(check)


def test_a_database_that_stopped_between_migrating_and_its_roles_is_set_up():
    """1.x committed the migrations of a first start before it made the roles."""
    async def check(pool):
        await run_historical_migrations(pool)
        await prepare_application_roles(TEST_DB)
        await prepare_application_roles(TEST_DB)
    _run(check)


def test_a_command_never_migrates_or_checks_a_database_that_is_behind():
    async def check(pool):
        await _schema_52(pool)
        # Drift the full contract would report, if it were checked.
        await _execute(pool, "GRANT SELECT ON public.api_grants TO odograph_runtime")
        with pytest.raises(SchemaPendingError, match="Start the app once"):
            async with application_role_pools(TEST_DB):
                pass
        assert await _version(pool) == SCHEMA_FLOOR
    _run(check)


# ---- while the app runs ----

def test_a_pooled_connection_checks_only_its_own_privileges(monkeypatch):
    async def check(pool):
        await prepare_application_roles(TEST_DB)
        validated, checked = [], []
        full, own = roles.validate_application_contract, roles.check_runtime_privileges

        async def count_full(conn, state):
            validated.append(conn.info.user)
            await full(conn, state)

        async def count_own(conn):
            checked.append(conn.info.user)
            await own(conn)

        monkeypatch.setattr(roles, "validate_application_contract", count_full)
        monkeypatch.setattr(roles, "check_runtime_privileges", count_own)
        async with application_role_pools(TEST_DB) as pools:
            at_start = list(validated)
            assert at_start[1:] == [CONTROL_ROLE, RUNTIME_ROLE]
            own_at_start = len(checked)
            async with pools.runtime.connection(), pools.runtime.connection(), pools.runtime.connection():
                pass
            assert validated == at_start
            assert len(checked) > own_at_start
    _run(check)


def test_the_hourly_check_ends_the_process_on_committed_drift_only(monkeypatch, caplog):
    ended = []
    monkeypatch.setattr(process_retention, "end_process", ended.append)

    async def check(pool):
        state = await prepare_application_roles(TEST_DB)
        async with pool.connection() as conn:
            await create_admin(conn, "check@example.invalid", "unused")
        async with application_role_pools(TEST_DB) as pools:
            worker = ContractCheckWorker(pools, state)
            await worker.run_once()
            await worker.run_once()
            assert ended == []
            # Seen with the rights of the restricted roles, and also when those
            # are too few to run the check.
            for statement, undo in (
                ("GRANT SELECT ON public.api_grants TO odograph_runtime",
                 "REVOKE SELECT ON public.api_grants FROM odograph_runtime"),
                ("REVOKE USAGE ON SCHEMA odograph_service FROM odograph_control",
                 "GRANT USAGE ON SCHEMA odograph_service TO odograph_control"),
            ):
                await _execute(pool, statement)
                try:
                    await worker.run_once()
                finally:
                    await _execute(pool, undo)
                assert ended == ["database role contract mismatch"]
                ended.clear()
            await worker.run_once()
            assert ended == []
    _run(check)
    assert "odograph_runtime public.api_grants" in caplog.text
