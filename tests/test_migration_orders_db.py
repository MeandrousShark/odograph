"""A 1.x migration ends the same before and after the 2.0 migrations.

1.x numbers its migrations 053 to 099 and 2.0 starts at 100, so a database can
apply a 1.x migration first, as a 1.x release did, or last, when 2.0 learns it
after its own. A change that brings a 1.x migration to this line adds a row to
ORDERS with its number and None: the shipped files then run in both orders.
Data is compared only where rows exist, so that change also seeds in SEED every
table and kind of row its migration touches.

Set TEST_DATABASE_URL only to a throwaway Postgres/PostGIS instance -- the
target database's public schema is dropped and recreated.
"""
from __future__ import annotations

import asyncio
import os
import shutil

import pytest

import app.application_roles as roles_module
import app.db as db_module
from app.application_roles import prepare_application_roles, validate_application_contract
from app.db import (
    MIGRATIONS_DIR, SCHEMA_FLOOR, SchemaTooNewError, apply_migrations, check_ledger,
    lock_migrations, make_pool, read_ledger,
)
from conftest import run_migrations, bootstrap_test_account, drop_and_recreate_schema

TEST_DB = os.environ.get("TEST_DATABASE_URL")
pytestmark = [
    pytest.mark.skipif(not TEST_DB, reason="requires disposable PostGIS"),
    pytest.mark.usefixtures("restores_test_schema_after_module"),
]

FIRST_2_0 = 100
SYNTHETIC = {
    "053_synthetic.sql": """-- migration-class: rewrite
ALTER TABLE public.trips ADD COLUMN synthetic_late text;
UPDATE public.trips SET synthetic_late = 'late ' || id, purpose = btrim(purpose);
CREATE INDEX trips_synthetic_late_idx ON public.trips (account_id, synthetic_late);
CREATE TABLE public.synthetic_reference (id int PRIMARY KEY, label text NOT NULL);
ALTER TABLE public.synthetic_reference OWNER TO odograph_migrate;
GRANT SELECT ON public.synthetic_reference TO odograph_runtime;
INSERT INTO public.synthetic_reference VALUES (1, 'late');
INSERT INTO public.places (account_id, name, kind, geom) SELECT account_id, 'Late', 'other', geom FROM public.places;
""",
    "100_synthetic.sql": """-- migration-class: rewrite
ALTER TABLE public.trips ADD COLUMN synthetic_basis text NOT NULL DEFAULT 'detected';
UPDATE public.trips SET synthetic_basis = source::text, notes = upper(notes);
ALTER TABLE public.trips ADD CONSTRAINT trips_synthetic_basis_known
    CHECK (synthetic_basis IN ('detected', 'manual'));
""",
}
# Each file sets its own value, so the one applied last wins: a statement, then
# what 053 and 100 put in it.
CONFLICTS = (
    ("ALTER TABLE public.trips SET (fillfactor = {})", 70, 90),
    ("COMMENT ON TABLE public.trips IS '{}'", "late", "main"),
    ('ALTER TABLE public.places ALTER COLUMN name TYPE text COLLATE "{}"', "C", "POSIX"),
    ("ALTER DEFAULT PRIVILEGES IN SCHEMA public {} pg_monitor",
     "GRANT SELECT ON TABLES TO", "REVOKE SELECT ON TABLES FROM"),
    ("{} pg_monitor", "GRANT USAGE ON SCHEMA odograph_service TO", "REVOKE USAGE ON SCHEMA odograph_service FROM"),
    ("ALTER SEQUENCE public.places_id_seq INCREMENT BY {}", 2, 3),
    ("ALTER SEQUENCE public.trips_id_seq RESTART WITH {}", 500, 900),
    ("UPDATE public.trips SET purpose = '{}' WHERE source = 'detected'", "late", "main"),
    ("UPDATE public.places SET name = '{}'", "late", "main"),
    ("UPDATE public.vehicles SET name = '{}'", "late", "main"),
    ("UPDATE public.tracking_devices SET label = '{}'", "late", "main"),
    ("UPDATE public.points SET trigger = '{}'", "late", "main"),
    ("UPDATE public.stays SET point_count = {}", 2, 3),
    ("UPDATE public.raw_messages SET payload = to_jsonb({})", 2, 3),
    ("UPDATE public.detector_state SET detector_version = {}", 2, 3),
    ("UPDATE public.trip_boundary_overrides SET range_end = '2026-06-03T{}Z'", "12:00", "13:00"),
    ("UPDATE public.trip_warning_acks SET acknowledged_at = '2026-06-0{}T00:00Z'", 5, 6),
    ("UPDATE public.expenses SET notes = '{}'", "late", "main"),
    ("UPDATE public.odometer_readings SET note = '{}'", "late", "main"),
    ("UPDATE public.geocode_cache SET address = '{}'", "late", "main"),
)
CONFLICTING = {
    "053_synthetic.sql": "-- migration-class: rewrite\n" + "".join(
        statement.format(value) + ";\n" for statement, value, _ in CONFLICTS),
    "100_synthetic.sql": SYNTHETIC["100_synthetic.sql"] + "".join(
        statement.format(value) + ";\n" for statement, _, value in CONFLICTS),
}
SEEN = {"relations", "columns", "comments", "default privileges", "schemas", "sequences"} | {
    f"rows of {table}" for table in (
        "trips", "places", "vehicles", "tracking_devices", "points", "stays", "raw_messages", "detector_state",
        "trip_boundary_overrides", "trip_warning_acks", "expenses", "odometer_readings", "geocode_cache")}
# The 1.x migration that joins late, and synthetic files to use in place of the
# shipped ones after the floor.
ORDERS = {"synthetic": (53, SYNTHETIC)}
# The synthetic 053's entry in the role contract. A shipped migration brings its
# own in app/application_roles.py.
SYNTHETIC_TABLES = {"synthetic_reference": "reference"}

SEED = """
INSERT INTO tracking_devices (account_id, label) VALUES (41, 'phone');
INSERT INTO places (account_id, name, kind, geom) VALUES (41, 'Home', 'home', 'SRID=4326;POINT(-122 47)');
INSERT INTO trips (account_id, device, source, started_at, ended_at, distance_m, purpose, notes) VALUES
    (41, 'manual', 'manual', '2026-06-01T10:00Z', '2026-06-01T11:00Z', 1000, ' Client ', 'first'),
    (41, 'manual', 'manual', '2026-06-02T10:00Z', '2026-06-02T11:00Z', 2000, NULL, NULL);
INSERT INTO trips (account_id, device, tracking_device_id, source, started_at, ended_at, distance_m,
                   start_geom, start_place_id, vehicle_id)
    SELECT 41, 'phone', d.id, 'detected', '2026-06-03T10:00Z', '2026-06-03T11:00Z', 3000, p.geom, p.id, 1
    FROM tracking_devices d, places p;
INSERT INTO points (account_id, device, tracking_device_id, trip_id, recorded_at, geom)
    SELECT account_id, device, tracking_device_id, id, unnest(ARRAY[started_at, ended_at]), start_geom
    FROM trips WHERE source = 'detected';
INSERT INTO stays (account_id, device, tracking_device_id, started_at, ended_at, centroid, point_count)
    SELECT account_id, device, tracking_device_id, ended_at, ended_at, start_geom, 1
    FROM trips WHERE source = 'detected';
INSERT INTO raw_messages (account_id, tracking_device_id, payload) SELECT 41, id, '1' FROM tracking_devices;
INSERT INTO detector_state (account_id, tracking_device_id) SELECT 41, id FROM tracking_devices
    ON CONFLICT DO NOTHING;
INSERT INTO trip_boundary_overrides (account_id, device, tracking_device_id, kind, range_start, range_end)
    SELECT account_id, device, tracking_device_id, 'suppress', started_at, ended_at
    FROM trips WHERE source = 'detected';
INSERT INTO trip_warning_acks (account_id, trip_id, kind, trip_started_at, trip_ended_at)
    SELECT account_id, id, 'recording_gap', started_at, ended_at FROM trips WHERE source = 'detected';
INSERT INTO expenses (account_id, vehicle_id, trip_id, incurred_on, category, amount, treatment)
    SELECT account_id, vehicle_id, id, '2026-06-03', 'fuel', 5, 'fully_business'
    FROM trips WHERE source = 'detected';
INSERT INTO odometer_readings (account_id, vehicle_id, recorded_at, odometer_m)
    VALUES (41, 1, '2026-06-01T09:00Z', 5000);
INSERT INTO geocode_cache (account_id, lat, lon, address) VALUES (41, 47, -122, 'Home');
"""

NOT_AN_EXTENSIONS = (
    "NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.classid = {catalog}::regclass "
    "AND d.objid = {alias}.oid AND d.deptype = 'e')"
)
OURS = "('public', 'odograph_service')"


def _acl(column):
    return (f"(SELECT array_agg(concat_ws(' ', pg_get_userbyid(x.grantor), x.grantee::regrole, x.privilege_type, "
            f"x.is_grantable) ORDER BY 1) FROM aclexplode({column}) x)")


# Columns have no position here: it follows the order of the migrations, and
# nothing may depend on it.
CATALOGS = {
    "schemas": f"SELECT nspname, pg_get_userbyid(nspowner), {_acl('nspacl')} FROM pg_namespace "
               "WHERE nspname !~ '^pg_' AND nspname <> 'information_schema'",
    "default privileges": "SELECT pg_get_userbyid(defaclrole), defaclnamespace::regnamespace::text, defaclobjtype, "
                          f"{_acl('defaclacl')} FROM pg_default_acl",
    # Objects made after the server's own.
    "comments": "SELECT pg_describe_object(classoid, objoid, objsubid), description FROM pg_description "
                "WHERE objoid >= 16384",
    "sequences": "SELECT c.oid::regclass::text, s.seqtypid::regtype::text, s.seqstart, s.seqincrement, s.seqmin, "
                 "s.seqmax, s.seqcache, s.seqcycle FROM pg_sequence s JOIN pg_class c ON c.oid = s.seqrelid "
                 "WHERE c.relnamespace::regnamespace::text IN " + OURS,
    "relations": "SELECT c.oid::regclass::text, c.relkind, pg_get_userbyid(c.relowner), c.relrowsecurity, "
                 f"c.relforcerowsecurity, c.reloptions, {_acl('c.relacl')}, "
                 "CASE WHEN c.relkind IN ('v', 'm') THEN pg_get_viewdef(c.oid) END "
                 "FROM pg_class c WHERE c.relnamespace::regnamespace::text IN " + OURS,
    "columns": "SELECT c.oid::regclass::text, a.attname, format_type(a.atttypid, a.atttypmod), a.attnotnull, "
               "a.attidentity, a.attgenerated, a.attcollation::regcollation::text, pg_get_expr(ad.adbin, ad.adrelid), "
               f"{_acl('a.attacl')} "
               "FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid "
               "LEFT JOIN pg_attrdef ad ON ad.adrelid = c.oid AND ad.adnum = a.attnum "
               "WHERE a.attnum > 0 AND NOT a.attisdropped AND c.relkind <> 'i' "
               "AND c.relnamespace::regnamespace::text IN " + OURS,
    "constraints": "SELECT conrelid::regclass::text, conname, pg_get_constraintdef(oid), convalidated "
                   "FROM pg_constraint WHERE connamespace::regnamespace::text IN " + OURS,
    "indexes": "SELECT pg_get_indexdef(i.indexrelid), i.indisvalid FROM pg_index i "
               "JOIN pg_class c ON c.oid = i.indrelid WHERE c.relnamespace::regnamespace::text IN " + OURS,
    "triggers": "SELECT pg_get_triggerdef(oid), tgenabled FROM pg_trigger WHERE NOT tgisinternal",
    "policies": "SELECT schemaname, tablename, policyname, permissive, roles::text, cmd, qual, with_check "
                "FROM pg_policies",
    "functions": f"SELECT pg_get_functiondef(p.oid), pg_get_userbyid(p.proowner), {_acl('p.proacl')} FROM pg_proc p "
                 "WHERE p.prokind IN ('f', 'p') AND p.pronamespace::regnamespace::text IN " + OURS
                 + " AND " + NOT_AN_EXTENSIONS.format(catalog="'pg_proc'", alias="p"),
    "enums": "SELECT enumtypid::regtype::text, array_agg(enumlabel ORDER BY enumsortorder) FROM pg_enum GROUP BY 1",
}


async def _sequence_position(conn, name):
    return await (await conn.execute(f"SELECT last_value, is_called FROM {name}")).fetchone()


async def _state(conn):
    """Every catalog entry and row, with this transaction's own time and id masked."""
    state = {}
    for name, query in CATALOGS.items():
        state[name] = sorted(await (await conn.execute(query)).fetchall(), key=repr)
    state["sequences"] = [(*row, *await _sequence_position(conn, row[0])) for row in state["sequences"]]
    now, xid = await (await conn.execute(
        "SELECT to_jsonb(now())::text, '\"transaction_id\": \"' || pg_current_xact_id() || '\"'")).fetchone()
    tables = await (await conn.execute(
        "SELECT c.oid::regclass::text FROM pg_class c WHERE c.relkind = 'r' "
        "AND c.relnamespace::regnamespace::text IN " + OURS)).fetchall()
    for (table,) in tables:
        rows = await (await conn.execute(f"SELECT to_jsonb(t)::text FROM {table} t")).fetchall()
        state[f"rows of {table}"] = sorted(row[0].replace(now, '"now"').replace(xid, "xid") for row in rows)
    return state


async def _end_state(pool, stages):
    """Start a release with each stage's files in turn, then undo it all."""
    async with pool.connection() as conn:
        async with conn.transaction(force_rollback=True):
            await lock_migrations(conn)
            # A draw from a sequence outlives a rollback, unless the transaction
            # first gives the sequence new storage of its own.
            for (name,) in await (await conn.execute("SELECT seqrelid::regclass::text FROM pg_sequence")).fetchall():
                position = await _sequence_position(conn, name)
                await conn.execute(f"ALTER SEQUENCE {name} RESTART")
                await conn.execute("SELECT setval(%s, %s, %s)", (name, *position))
            for paths in stages:
                known = {db_module._migration_version(path) for path in paths}
                ledger = await read_ledger(conn)
                check_ledger(ledger, known)
                await apply_migrations(
                    conn, [path for path in paths if db_module._migration_version(path) not in ledger])
                assert await read_ledger(conn) == known
                # What the commit between two real starts settles.
                await conn.execute("SET CONSTRAINTS ALL IMMEDIATE; SET CONSTRAINTS ALL DEFERRED")
            # Today's contract holds only once every known migration is applied.
            await roles_module._apply_contract(conn, ())
            await validate_application_contract(conn, await roles_module._load_state(conn))
            return await _state(conn)


async def _both_orders(pool, tmp_path, late, synthetic):
    """The end states with migration `late` applied first and applied last."""
    paths = list(MIGRATIONS_DIR.glob("*.sql"))
    if synthetic is not None:
        extra = tmp_path / f"extra-{len(list(tmp_path.iterdir()))}"
        extra.mkdir()
        for name, text in synthetic.items():
            (extra / name).write_text(text)
        paths = [path for path in paths if db_module._migration_version(path) <= SCHEMA_FLOOR]
        paths += extra.iterdir()
    paths.sort(key=db_module._migration_version)
    on_1x = [path for path in paths if db_module._migration_version(path) < FIRST_2_0]
    without = [path for path in paths if db_module._migration_version(path) != late]
    assert len(on_1x) < len(paths) and len(without) < len(paths)
    return await _end_state(pool, [on_1x, paths]), await _end_state(pool, [without, paths])


@pytest.mark.parametrize("late,synthetic", ORDERS.values(), ids=ORDERS)
def test_a_1x_migration_ends_the_same_before_and_after_the_2_0_ones(monkeypatch, tmp_path, late, synthetic):
    floor = tmp_path / "floor"
    floor.mkdir()
    for path in MIGRATIONS_DIR.glob("*.sql"):
        if db_module._migration_version(path) <= SCHEMA_FLOOR:
            shutil.copy(path, floor / path.name)

    async def run():
        pool = make_pool(TEST_DB)
        await pool.open(wait=True)
        try:
            await drop_and_recreate_schema(pool)
            with monkeypatch.context() as patch:
                patch.setattr(db_module, "MIGRATIONS_DIR", floor)
                # The migration that drops it is not among these files.
                patch.setattr(roles_module, "RETIRED_FUNCTIONS", ())
                await run_migrations(pool)
                await prepare_application_roles(TEST_DB)
            await bootstrap_test_account(pool)
            async with pool.connection() as conn:
                await conn.execute(SEED)

            with monkeypatch.context() as patch:
                if synthetic is not None:
                    patch.setattr(roles_module, "TABLES", {**roles_module.TABLES, **SYNTHETIC_TABLES})
                    patch.setattr(roles_module, "RETIRED_FUNCTIONS", ())
                first, last = await _both_orders(pool, tmp_path, late, synthetic)
            for part in first:
                assert first[part] == last[part], part
            assert first.keys() == last.keys()

            # The comparison sees an order that matters.
            with monkeypatch.context() as patch:
                patch.setattr(roles_module, "RETIRED_FUNCTIONS", ())
                first, last = await _both_orders(pool, tmp_path, 53, CONFLICTING)
            assert {part for part in first if first[part] != last[part]} == SEEN
            assert {row[0] for row in set(first["sequences"]) ^ set(last["sequences"])} == {
                "places_id_seq", "trips_id_seq"}

            async with pool.connection() as conn:
                await conn.execute("INSERT INTO schema_migrations (version) VALUES (%s)", (late,))
                ledger = await read_ledger(conn)
                with pytest.raises(SchemaTooNewError, match=f"has migration {late}, which this image does not know"):
                    check_ledger(ledger, {*range(1, SCHEMA_FLOOR + 1), FIRST_2_0})
        finally:
            await pool.close()

    asyncio.run(run())
