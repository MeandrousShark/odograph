"""Shared fixtures for tests/*_db.py.

Every DB-backed test opens its own psycopg pool inside its own
``asyncio.run()`` (see any ``tests/test_*_db.py``'s ``_scenario`` helper): a
psycopg async pool is bound to the event loop that opened it, and
``asyncio.run()`` creates a fresh loop on every call. That rules out a single
session-scoped *pool* shared across tests without either rewriting every test
onto one shared loop or adding pytest-asyncio, and neither is in scope here.
What this module shares instead is the one-time migration work and the reset
between tests.

Import this module by its bare name, ``from conftest import ...``, not as
``tests.conftest``. pytest collects ``tests/conftest.py`` as the top-level
module ``conftest`` (``tests/`` has no ``__init__.py``), so a dotted import
creates a second, independent module object whose module-level state (the
seed snapshot and schema-object baseline below) was never populated by the
session fixture.
"""
from __future__ import annotations

import asyncio
import os
import sys
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fastapi.templating import Jinja2Templates
import jinja2
import psycopg
from psycopg import sql
from psycopg_pool import AsyncConnectionPool
import pytest

from app.db import (
    FIRST_2_0_MIGRATION, MIGRATIONS_DIR, apply_migrations, lock_migrations, make_pool, pending_migrations,
    read_ledger,
)
from app.local_auth import hash_password
from app.account_context import (
    CONTROL_ROLE, RUNTIME_ROLE, AccountPool, AccountPrincipal, account_id,
)
from app.role_setup import RolePools, role_conninfo
import case_time_limit
import suite_cost
import timing_records

TEST_DB = os.environ.get("TEST_DATABASE_URL")
LATEST_SCHEMA_VERSION = max(int(path.name.split("_", 1)[0]) for path in MIGRATIONS_DIR.glob("*.sql"))

# A persistent QA database, `mileage_devsite`, lives on the same machine and
# holds hand-built data that is expensive to recreate. A stray
# TEST_DATABASE_URL must never let a reset below truncate it, so the allowed
# name is spelled out rather than inferred from convention.
_ALLOWED_DATABASE_NAMES = {"mileage"}

_RESET_EXCLUDED_TABLES = {"spatial_ref_sys", "schema_migrations"}

# {table: (columns, rows)} for every table a fresh migration run leaves
# non-empty, captured once per session immediately after that run (see
# `_migrated_schema` below) and restored after every per-test truncate.
# Fresh migrations currently seed detector_state, mileage_rates, tag_rules,
# vehicles, and app_settings, but this dict is populated from the catalog
# rather than hardcoded, so a later migration's seed data is picked up
# automatically.
class SeedSnapshot(dict):
    """Rows and sequence state, including empty tables whose seeds were retired."""

    def __init__(self):
        super().__init__()
        self.sequences = {}


_seed_snapshot = SeedSnapshot()

# Every function/trigger name attached to something in schema public right
# after the session's one migration run. TRUNCATE removes rows, not schema
# objects, so a test that creates a trigger or function and does not drop
# it again would otherwise leak into every later test in the session. This
# is a checked invariant, not a cleanup mechanism: reset_db() raises if the
# current set has grown past this baseline, so the leak fails loudly in the
# test that caused it rather than as an unrelated failure elsewhere.
_schema_object_baseline: set[str] = set()


def pytest_configure(config) -> None:
    timing_records.activate(config, LATEST_SCHEMA_VERSION)
    case_time_limit.activate(config)


class MemoryBytecodeCache(jinja2.BytecodeCache):
    """Compiled templates kept for the session, keyed by name and file.

    A stored entry is used only while its source checksum matches, so an
    edited template compiles again.
    """

    def __init__(self):
        self.entries: dict[str, tuple[str, Any]] = {}

    def load_bytecode(self, bucket) -> None:
        entry = self.entries.get(bucket.key)
        if entry is not None and entry[0] == bucket.checksum:
            bucket.code = entry[1]

    def dump_bytecode(self, bucket) -> None:
        self.entries[bucket.key] = (bucket.checksum, bucket.code)

    def clear(self) -> None:
        self.entries.clear()


template_bytecode_cache = MemoryBytecodeCache()


class _CachedTemplates(Jinja2Templates):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.env.bytecode_cache = template_bytecode_cache


@pytest.fixture(scope="session", autouse=True)
def _shared_template_bytecode():
    """Share compiled templates across the fresh environments tests build.

    Each make_templates() call still gets its own environment, because its
    globals carry config (time zone, version, tiles, thresholds). Only
    compiled code, which does not depend on them, is shared.
    """
    # Imported here: app.main configures logging at import, which must not
    # happen before pytest installs its log handlers.
    import app.main

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(app.main, "Jinja2Templates", _CachedTemplates)
        yield


@pytest.fixture(autouse=True)
def _process_retention_never_exits(monkeypatch):
    """A retained lease ends the process; a test must never end pytest."""
    from app import process_retention

    monkeypatch.setattr(process_retention, "_exit", lambda status: None)
    yield
    process_retention._reset()


@pytest.fixture(autouse=True)
def _explicit_domain_capacity(monkeypatch, request):
    """Give legacy domain fixtures explicit owners without a serving bypass.

    Capacity contract tests use real admission setup and retain strict rejection
    of ownerless work. Other tests invoke hashing/rendering directly, outside
    HTTP dispatch; their blocking work gets a test-owned authentication slot.
    """
    from fastapi import FastAPI
    from app.capacity import AdmissionManager, current_owner, owned_thread

    if request.node.get_closest_marker("capacity_contract"):
        return

    original_init = FastAPI.__init__

    def fixture_app_init(app, *args, **kwargs):
        original_init(app, *args, **kwargs)
        app.state.capacity = AdmissionManager()

    monkeypatch.setattr(FastAPI, "__init__", fixture_app_init)

    async def fixture_thread(function, *args, **kwargs):
        if current_owner() is not None:
            return await owned_thread(function, *args, **kwargs)
        async with AdmissionManager().operation("auth_interactive"):
            return await owned_thread(function, *args, **kwargs)

    for name, module in tuple(sys.modules.items()):
        if name.startswith("app.") and name != "app.capacity" and getattr(module, "owned_thread", None) is owned_thread:
            monkeypatch.setattr(module, "owned_thread", fixture_thread)


def _database_name(pool) -> str | None:
    return psycopg.conninfo.conninfo_to_dict(pool.conninfo).get("dbname")


def _check_allowed_database(pool) -> None:
    name = _database_name(pool)
    if name not in _ALLOWED_DATABASE_NAMES:
        raise RuntimeError(
            f"refusing to reset database {name!r}: not in the test allowlist "
            f"{sorted(_ALLOWED_DATABASE_NAMES)} (see tests/conftest.py)"
        )


async def _public_tables(conn) -> list[str]:
    cur = await conn.execute(
        "SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY tablename"
    )
    return [row[0] for row in await cur.fetchall()]


async def _table_columns(conn, table: str) -> list[str]:
    cur = await conn.execute(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_schema = 'public' AND table_name = %s ORDER BY ordinal_position",
        (table,),
    )
    return [row[0] for row in await cur.fetchall()]


async def _reset_target_tables(conn) -> list[str]:
    tables = await _public_tables(conn)
    return [t for t in tables if t not in _RESET_EXCLUDED_TABLES]


async def _truncate_all(conn) -> None:
    tables = await _reset_target_tables(conn)
    if not tables:
        return
    quoted = ", ".join(f'"{t}"' for t in tables)
    await conn.execute(f"TRUNCATE TABLE {quoted} RESTART IDENTITY CASCADE")


async def _schema_object_names(conn) -> set[str]:
    """Every function and non-internal trigger name in schema public.

    `tgisinternal` triggers are Postgres's own foreign-key enforcement,
    created and dropped alongside the constraint itself, never by a test
    directly, so they are excluded to keep the baseline focused on the
    ad hoc objects a test might create.
    """
    cur = await conn.execute(
        "SELECT p.proname FROM pg_proc p "
        "JOIN pg_namespace n ON n.oid = p.pronamespace "
        "WHERE n.nspname = 'public'"
    )
    functions = {f"function:{row[0]}" for row in await cur.fetchall()}
    cur = await conn.execute(
        "SELECT t.tgname FROM pg_trigger t "
        "JOIN pg_class c ON c.oid = t.tgrelid "
        "JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = 'public' AND NOT t.tgisinternal"
    )
    triggers = {f"trigger:{row[0]}" for row in await cur.fetchall()}
    return functions | triggers


async def _check_no_leaked_schema_objects(conn) -> None:
    leaked = sorted(await _schema_object_names(conn) - _schema_object_baseline)
    if leaked:
        raise RuntimeError(
            f"schema objects created since the session baseline were never "
            f"dropped: {leaked}. reset_db() only truncates data; a test that "
            f"creates a trigger or function must drop it before finishing "
            f"(see tests/test_trip_delete_db.py's _delete_rollback_scenario "
            f"for the pattern)."
        )


async def capture_seed_snapshot(pool) -> dict[str, tuple[list[str], list[tuple]]]:
    """Return every public table's full contents, keyed by table name, for
    every table that currently has at least one row.

    Called once per session right after the one migration run. Also called
    directly by the equivalence test in tests/test_conftest_db.py, which
    needs its own independently-timed snapshot (values like a `DEFAULT
    now()` column would otherwise differ from the session's) rather than
    reusing `_seed_snapshot`.
    """
    snapshot = SeedSnapshot()
    async with pool.connection() as conn:
        for table in await _reset_target_tables(conn):
            columns = await _table_columns(conn, table)
            quoted_columns = ", ".join(f'"{c}"' for c in columns)
            cur = await conn.execute(f'SELECT {quoted_columns} FROM "{table}"')
            rows = await cur.fetchall()
            if rows:
                snapshot[table] = (columns, rows)
        cur = await conn.execute("SELECT sequencename FROM pg_sequences WHERE schemaname='public'")
        for (sequence,) in await cur.fetchall():
            cur = await conn.execute(sql.SQL("SELECT last_value,is_called FROM {}").format(sql.Identifier("public", sequence)))
            snapshot.sequences[sequence] = await cur.fetchone()
    return snapshot


async def _restore_seed_snapshot(
    conn, snapshot: dict[str, tuple[list[str], list[tuple]]]
) -> None:
    for table, (columns, rows) in snapshot.items():
        quoted_columns = ", ".join(f'"{c}"' for c in columns)
        placeholders = ", ".join(["%s"] * len(columns))
        # OVERRIDING SYSTEM VALUE: a captured identity column's id must be
        # reinserted verbatim (RESTART IDENTITY reset its sequence back to
        # the start), not replaced with a freshly generated one. It is a
        # harmless no-op on the tables here with no identity column at all.
        async with conn.cursor() as cur:
            await cur.executemany(
                f'INSERT INTO "{table}" ({quoted_columns}) OVERRIDING SYSTEM VALUE '
                f'VALUES ({placeholders})',
                rows,
            )
        for column in columns:
            cur = await conn.execute(
                "SELECT pg_get_serial_sequence(%s, %s)", (table, column)
            )
            sequence = (await cur.fetchone())[0]
            if sequence is None:
                continue
            # Same fix migrations/020_accounts.sql applies after its own
            # explicit-id insert: restoring ids via OVERRIDING SYSTEM VALUE
            # does not advance the sequence, so the next app-generated id
            # would collide with a restored one without this.
            await conn.execute(
                f'SELECT setval(%s, COALESCE((SELECT max("{column}") FROM "{table}"), 1), '
                f'EXISTS (SELECT 1 FROM "{table}"))',
                (sequence,),
            )
    for sequence, (value, called) in getattr(snapshot, "sequences", {}).items():
        await conn.execute("SELECT setval(%s,%s,%s)", ("public." + sequence, value, called))


async def run_migrations(pool, config=None) -> None:
    """Migrate without applying the role contract, which the app never does.

    For tests that need a schema before its roles, and for one migration.
    """
    async with pool.connection() as conn:
        await lock_migrations(conn)
        pending = await pending_migrations(conn)
        await apply_migrations(conn, pending.values(), config)


@timing_records.timed("provision_roles")
async def provision_test_roles(pool) -> None:
    """Provision the real restricted roles on a freshly migrated test schema."""
    from app.application_roles import prepare_application_roles
    await create_role_state(pool)
    await prepare_application_roles(pool.conninfo)


async def create_role_state(pool) -> None:
    """Give a migrated schema without role state its state, roles and contract.

    The app refuses such a database once it has a 2.0 migration, because it
    never commits one. Tests that migrate first and add the roles later, or
    replace the role state, call this in between.
    """
    from app import application_roles as roles
    async with pool.connection() as conn:
        applied = await read_ledger(conn) or {0}
        if max(applied) < FIRST_2_0_MIGRATION or await roles._has_role_state(conn):
            return
        await roles._check_role_database_ownership(conn)
        await roles._create_role_state(conn)
        await roles._create_identities(conn)
        await roles._apply_contract(conn, ())


async def _is_provisioned(conn) -> bool:
    cur = await conn.execute("SELECT to_regclass('odograph_service.managed_role_state') IS NOT NULL")
    return (await cur.fetchone())[0]


@timing_records.timed("reset_db")
async def reset_db(pool) -> None:
    """Truncate every table in schema public except spatial_ref_sys and
    schema_migrations, then restore the rows a fresh migration run seeds.

    Replaces every test file's old private `_reset_schema`/`_reset` helper
    (drop schema, replay all migrations). Callable directly from a test's
    own asyncio.run(), not only as first-thing setup: a handful of tests
    reset mid-scenario too (importing over an existing dataset, for
    instance).
    """
    _check_allowed_database(pool)
    async with pool.connection() as conn:
        functions = await _schema_object_names(conn)
        provisioned = await _is_provisioned(conn)
    # A safety net only: tests that replay SQL without role setup restore
    # the schema when they finish, so ordinary tests rarely pay for this.
    required = {"function:bootstrap_first_account", "function:assert_account_active",
                "function:assert_tracking_credential"}
    if not required <= functions or not provisioned:
        await full_schema_reset(pool)
        await provision_test_roles(pool)
    async with pool.connection() as conn:
        await _check_no_leaked_schema_objects(conn)
        await _truncate_all(conn)
        await _restore_seed_snapshot(conn, _seed_snapshot)


@timing_records.timed("schema_drop")
async def drop_and_recreate_schema(pool) -> None:
    """Bare DROP SCHEMA/CREATE SCHEMA, with no migration replay.

    Only for tests of the migration runner, a specific migration's
    data-preserving behavior, or committed schema drift, which genuinely need
    a real drop rather than the truncate-and-restore reset above.
    tests/test_schema_replay_allowlist.py pins the modules that may call it.
    """
    _check_allowed_database(pool)
    # Dropping the role state lets the next provisioning rotate passwords.
    await close_restricted_role_pools(pool)
    async with pool.connection() as conn:
        await conn.execute("DROP SCHEMA IF EXISTS odograph_service CASCADE; DROP SCHEMA public CASCADE; CREATE SCHEMA public;")


@timing_records.timed("schema_replay")
async def full_schema_reset(pool) -> None:
    """Drop, recreate, and replay every migration from scratch.

    Same allowlisted callers as drop_and_recreate_schema above.
    """
    await drop_and_recreate_schema(pool)
    with timing_records.span("migrations"):
        await run_migrations(pool)
    async with pool.connection() as conn:
        for filename in ("account_bootstrap.sql", "account_admission.sql", "tracking_admission.sql"):
            await conn.execute((Path(__file__).resolve().parents[1] / "scripts" / "sql" / filename).read_text())


async def restore_test_schema(pool) -> None:
    """Replay every migration and provision the roles, as the session does.

    The exit step for a test that drops, partly replays or alters the schema,
    so the next test's reset_db() never pays for that replay itself.
    """
    await full_schema_reset(pool)
    await provision_test_roles(pool)


def run_with_test_pool(action) -> None:
    """Run `action(pool)` on a privileged test pool in its own event loop."""

    async def run() -> None:
        pool = make_pool(TEST_DB)
        await pool.open(wait=True)
        try:
            await action(pool)
        finally:
            await pool.close()

    asyncio.run(run())


@pytest.fixture
def restores_test_schema(monkeypatch):
    """Teardown replays and reprovisions after a schema-altering test.

    Runs even when the test fails. The test's monkeypatches are undone first
    so the restore runs unpatched migration and provisioning code.
    """
    yield
    monkeypatch.undo()
    if TEST_DB:
        run_with_test_pool(restore_test_schema)


@pytest.fixture(scope="module")
def restores_test_schema_after_module():
    """Like restores_test_schema, once after the whole module.

    Only for a module whose every case starts by dropping the schema, so no
    case depends on the state the one before it left behind.
    """
    yield
    if TEST_DB:
        run_with_test_pool(restore_test_schema)


@pytest.fixture(scope="module")
def unprovisioned_public_schema():
    """Replay schema public once, without role state, for a whole module.

    For modules whose scenarios build the P0 fixture and DROP OWNED BY and
    DROP ROLE the cluster-wide roles (tests/test_account_context_db.py and
    its importers). With no application object depending on those roles,
    DROP OWNED cannot destroy part of the application schema. No scenario
    touches public, so the module provisions the roles once at the end.
    """
    if TEST_DB:
        run_with_test_pool(full_schema_reset)
    yield
    if TEST_DB:
        run_with_test_pool(provision_test_roles)


@pytest.fixture
def restores_test_roles(monkeypatch):
    """Teardown provisions roles after a test that dropped only role state."""
    yield
    monkeypatch.undo()
    if TEST_DB:
        run_with_test_pool(provision_test_roles)


@dataclass(frozen=True, slots=True)
class FixtureAccountPool(AccountPool):
    """An account pool on the real restricted runtime role.

    `control_pool` is the restricted control role the application uses for
    identity work. `admin_pool` is the privileged test pool; use it only to
    seed, reset and assert, never as an application pool.
    """

    control_pool: Any = None
    admin_pool: Any = None


async def close_restricted_role_pools(pool) -> None:
    pools = getattr(pool, "_odograph_role_pools", None)
    if pools is not None:
        pool._odograph_role_pools = None
        await pools.runtime.close()
        await pools.control.close()


async def restricted_role_pools(pool) -> RolePools:
    """Real control and runtime pools, closed together with privileged `pool`.

    Pools are bound to the test's event loop, so they live on the privileged
    pool the test already opens and closes, rather than per session.
    """
    pools = getattr(pool, "_odograph_role_pools", None)
    if pools is not None:
        return pools
    from app.application_roles import _load_state
    async with pool.connection() as conn:
        provisioned = await _is_provisioned(conn)
    if not provisioned:
        await provision_test_roles(pool)
    async with pool.connection() as conn:
        state = await _load_state(conn)
    opened = []
    try:
        for role in (CONTROL_ROLE, RUNTIME_ROLE):
            restricted = AsyncConnectionPool(
                role_conninfo(pool.conninfo, state, role), min_size=1, max_size=6,
                open=False, name=f"test-{role}")
            opened.append(restricted)
            await restricted.open(wait=True, timeout=10)
    except BaseException:
        for restricted in reversed(opened):
            await restricted.close()
        raise
    pools = RolePools(control=opened[0], runtime=opened[1])
    pool._odograph_role_pools = pools
    if not hasattr(pool, "_odograph_close"):
        pool._odograph_close = pool.close

        async def close(*args, **kwargs):
            try:
                await close_restricted_role_pools(pool)
            finally:
                await pool._odograph_close(*args, **kwargs)

        pool.close = close
    return pools


@asynccontextmanager
async def provisioned_role_pools(pool):
    """Real control and runtime pools for one block, then closed.

    A stand-in for app.application_roles.application_role_pools() in tests
    that are not about it: that validates the role contract three times, which
    adds up over the suite.
    tests/test_application_roles_db.py covers the real pools.
    """
    try:
        yield await restricted_role_pools(pool)
    finally:
        await close_restricted_role_pools(pool)


_password_hash: str | None = None


def _fixture_password_hash() -> str:
    """One real hash of "test-password" per session, at production cost.

    Scrypt is deliberately slow, and every bootstrap paid it again. The hash
    function is bound at import, so a test that patches it cannot change
    what later fixtures store.
    """
    global _password_hash
    if _password_hash is None:
        with timing_records.span("hash_password"):
            _password_hash = hash_password("test-password")
    return _password_hash


@timing_records.timed("account_bootstrap")
async def bootstrap_test_account(pool, *, owner_id: int = 41, email="development@localhost.invalid") -> FixtureAccountPool:
    """Create a real owner explicitly; no production default owner is added.

    `pool` is the privileged test pool. The returned account pool runs on the
    restricted runtime role, where row-level security is enforced.
    """
    from app.accounts import create_admin
    async with pool.connection() as conn:
        await conn.execute("SELECT setval(pg_get_serial_sequence('accounts','id'), %s, false)", (owner_id,))
        # Existing personal fixtures name their default vehicle explicitly as 1.
        await conn.execute("SELECT setval(pg_get_serial_sequence('vehicles','id'), 1, false)")
        account = await create_admin(conn, email, _fixture_password_hash())
    return await account_pool(pool, account["id"], account["is_enabled"], account["auth_version"])


async def account_pool(pool, owner: int, enabled: bool = True, auth_version: int = 1) -> FixtureAccountPool:
    """Bind an existing account to the restricted runtime role."""
    pools = await restricted_role_pools(pool)
    return FixtureAccountPool(pools.runtime, AccountPrincipal(owner, enabled, auth_version),
                              control_pool=pools.control, admin_pool=pool)


async def add_test_account(pool, owner: int, *, email: str | None = None, admin: bool = False) -> FixtureAccountPool:
    """Add another account with the production defaults, for isolation tests."""
    async with pool.connection() as conn:
        await conn.execute(
            "INSERT INTO accounts(id,email,password_hash,is_admin) VALUES (%s,%s,'unused',%s)",
            (owner, email or f"account-{owner}@example.invalid", admin))
        # The same defaults scripts/sql/account_bootstrap.sql gives an owner.
        await conn.execute("INSERT INTO account_settings(account_id) VALUES (%s)", (owner,))
        await conn.execute("INSERT INTO vehicles(account_id,name,is_default) VALUES (%s,'My Car',true)", (owner,))
        await conn.execute(
            "INSERT INTO tag_rules(account_id,a_kind,b_kind,category) "
            "VALUES (%s,'home','work','personal'),(%s,'work','work','business')", (owner, owner))
        await conn.execute(
            "INSERT INTO mileage_rates(account_id,year,rate_per_mi,rate_h2_per_mi,h2_start_month) "
            "SELECT %s,year,rate_per_mi,rate_h2_per_mi,h2_start_month FROM reference_mileage_rates", (owner,))
    return await account_pool(pool, owner)


async def reset_account_db(pool, **kwargs) -> FixtureAccountPool:
    await reset_db(pool)
    return await bootstrap_test_account(pool, **kwargs)


async def seed_tracking_device(conn, label="phone", *, device_id=None) -> int:
    """Fixture writer with explicit ownership and stable stream identity."""
    owner = account_id(conn)
    if device_id is None:
        cur = await conn.execute("INSERT INTO tracking_devices(account_id,label) VALUES(%s,%s) RETURNING id", (owner, label))
    else:
        cur = await conn.execute("INSERT INTO tracking_devices(account_id,label,id) VALUES(%s,%s,%s) RETURNING id", (owner, label, device_id))
    stream = (await cur.fetchone())[0]
    await conn.execute("INSERT INTO detector_state(account_id,tracking_device_id) VALUES(%s,%s)", (owner, stream))
    return stream


async def finite_test_grant(conn, owner: int) -> None:
    """Give `owner` the 1.0 finite limits as a custom grant, before a test narrows them.

    Fixture owners are administrators, whose grants are unlimited.
    `conn` must bypass row-level security.
    """
    await conn.execute(
        "UPDATE storage_grants SET limit_mode='custom',account_limit_bytes=%s,"
        "raw_limit_bytes=%s,enhancement_limit_bytes=%s WHERE account_id=%s",
        (2 * 1024 ** 3, 256 * 1024 ** 2, 128 * 1024 ** 2, owner))


# Every collected case must carry exactly one of these three, so a coder
# session can select a cheap subset instead of the full suite (enforced by
# tests/test_tier_markers.py's
# test_every_collected_case_has_exactly_one_tier_marker).
_TIER_MARKER_NAMES = {"unit", "ops", "db"}

# Files whose cases shell out to a script/binary, or read repo configuration
# (workflow YAML, compose, the Dockerfile, dependency lock files, or
# cross-file path references) as the thing under test, rather than
# exercising app logic directly. Kept as an explicit list rather than a
# second filename convention: unlike the "_db" suffix, "shells out or reads
# repo metadata" has no single reliable name pattern to key off.
_OPS_MODULE_STEMS = {
    "test_archive_client_js",
    "test_backup_restore_scripts",
    "test_case_time_limit",
    "test_ci_serial_timeout",
    "test_ci_workflow",
    "test_compose_config",
    "test_compose_try",
    "test_db_image_identity_script",
    "test_dependency_locks",
    "test_deployment_contract",
    "test_devsite_script",
    "test_generate_env_script",
    "test_restore_database_real",
    "test_install_smoke",
    "test_no_dashes",
    "test_provision_osrm_script",
    "test_rehearse_upgrade_script",
    "test_render_try_compose",
    "test_public_docs",
    "test_public_tree",
    "test_release_contract",
    "test_release_gate",
    "test_release_notes",
    "test_release_preflight",
    "test_release_workflow",
    "test_security_workflow",
    "test_stale_module_references",
    "test_test_db_script",
    "test_timing_records",
    "test_trip_record_script",
    "test_upgrade_check_script",
    "test_verify_image_script",
    "test_version_identity",
    "test_workflow_action_pins",
}


SHARD_ENV = "ODOGRAPH_SHARD"
SHARD_DIGEST_ENV = "ODOGRAPH_SHARD_DIGEST"


def shard_from_env() -> tuple[int, int] | None:
    """Parse ODOGRAPH_SHARD=K/N; unset or empty means no sharding."""
    value = os.environ.get(SHARD_ENV, "")
    if not value:
        return None
    try:
        return suite_cost.parse_spec(value)
    except ValueError:
        pytest.exit(f"{SHARD_ENV} must be K/N with 1 <= K <= N, got {value!r}",
                    returncode=pytest.ExitCode.USAGE_ERROR)


def _select_shard(config, items: list) -> None:
    """Keep only shard K of the N-way plan over every tier.

    Whole files stay together so file-local ordering and cleanup hold. CI
    sets the plan job's collection digest; a shard whose own collection or
    shard count differs would run a different partition, so it stops.
    """
    shard = shard_from_env()
    if shard is None:
        return
    index, count = shard
    weights = suite_cost.file_weights(
        (item.nodeid, item.get_closest_marker("db") is not None) for item in items)
    expected = os.environ.get(SHARD_DIGEST_ENV, "")
    if expected:
        digest = suite_cost.collection_digest(item.nodeid for item in items)
        if digest != expected:
            pytest.exit(f"{SHARD_DIGEST_ENV} is {expected} but this collection's digest is "
                        f"{digest}; the plan and this shard collected different suites",
                        returncode=pytest.ExitCode.USAGE_ERROR)
        try:
            planned = suite_cost.shard_count(weights)
        except suite_cost.CapacityError as error:
            pytest.exit(str(error), returncode=pytest.ExitCode.USAGE_ERROR)
        if planned != count:
            pytest.exit(f"{SHARD_ENV} asks for {count} shards but this collection plans "
                        f"{planned}", returncode=pytest.ExitCode.USAGE_ERROR)
    if count > len(weights):
        pytest.exit(f"{SHARD_ENV} asks for {count} shards but only {len(weights)} test "
                    "files were collected", returncode=pytest.ExitCode.USAGE_ERROR)
    keep = set(suite_cost.assign(weights, count)[index - 1])
    deselected = [item for item in items if suite_cost.file_of(item.nodeid) not in keep]
    if deselected:
        config.hook.pytest_deselected(items=deselected)
        items[:] = [item for item in items if suite_cost.file_of(item.nodeid) in keep]


def pytest_collection_modifyitems(config, items: list) -> None:
    """Give every collected case exactly one tier marker: unit, ops, or db.

    The "_db" filename suffix is a reliable signal for most DB-backed cases,
    and an explicit module list covers the rest of what shells out or reads
    repo metadata; everything left over is unit. Both signals are wrong for
    a few cases -- test_event_loop_offload.py, and three cases within
    test_worker_lifecycle.py, need TEST_DATABASE_URL despite not matching
    either convention -- so those declare pytest.mark.db directly, and a
    case that already carries a tier marker of its own is left alone here
    rather than overridden.

    Must run before pytest's own -m/-k selection, which is also implemented
    as a pytest_collection_modifyitems hook: a marker only affects -m
    filtering if it exists by the time that hook runs. conftest.py hooks
    run ahead of pytest's builtin ones by default, but this is exercised
    directly (pytest -m unit/-m ops/-m db each selecting the right count)
    rather than relied on implicitly.

    Each CI shard job runs only its share of the suite, so no single job
    sees every case; a case with two explicit tiers is refused here rather
    than only in tests/test_tier_markers.py.
    """
    for item in items:
        tiers = _TIER_MARKER_NAMES & {mark.name for mark in item.iter_markers()}
        if len(tiers) > 1:
            pytest.exit(f"{item.nodeid} has more than one tier marker: {sorted(tiers)}",
                        returncode=pytest.ExitCode.USAGE_ERROR)
        if tiers:
            continue
        stem = item.path.stem
        if stem.endswith("_db"):
            item.add_marker(pytest.mark.db)
        elif stem in _OPS_MODULE_STEMS:
            item.add_marker(pytest.mark.ops)
        else:
            item.add_marker(pytest.mark.unit)
    _select_shard(config, items)


@pytest.fixture(scope="session", autouse=True)
def _migrated_schema() -> None:
    """Establish canonical schema state once for the whole test session, and
    capture both the seed snapshot every per-test reset_db() restores and
    the schema-object baseline it checks against.

    Drops and replays rather than assuming the target database is already
    clean or already at the current version: a reused disposable container,
    or one shared across runs, may carry migration-created objects without a
    schema_migrations table, which would make a bare run_migrations() see
    version 0, replay 001_init.sql, and die on a duplicate-object error. It
    would also mean capturing whatever that container's last session left
    behind and restoring it every reset as if it were seed data. One
    drop-and-replay per session is negligible next to the per-test saving,
    and it makes the session's starting state independent of container
    history.

    Runs in its own throwaway event loop, matching every *_db.py test's own
    asyncio.run() convention: psycopg's async pool is bound to the loop
    that opened it, so this cannot share a loop, or a pool, with the tests
    that follow.
    """
    if not TEST_DB:
        return

    async def _run() -> None:
        pool = make_pool(TEST_DB)
        await pool.open(wait=True)
        try:
            await full_schema_reset(pool)
            await provision_test_roles(pool)
            snapshot = await capture_seed_snapshot(pool)
            _seed_snapshot.update(snapshot)
            _seed_snapshot.sequences.update(snapshot.sequences)
            async with pool.connection() as conn:
                _schema_object_baseline.update(await _schema_object_names(conn))
        finally:
            await pool.close()

    asyncio.run(_run())
