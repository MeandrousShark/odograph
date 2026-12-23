"""Import: DB-facing validation and mutation. `PortableImportError` carries
a structured, JSON-able report back to the route; everything else here needs
an open connection, either to check the clean-target precondition or to
insert a bundle that `normalize_bundle` has already validated.
"""
from __future__ import annotations

import logging
from typing import Any

from psycopg import errors
from psycopg.rows import dict_row
from app.account_context import account_id

from app.db import _fetch_schema_version
from app.detector.lock import lock_detector
from app.portable.format import SEEDED_TAG_RULES, SEEDED_VEHICLE

log = logging.getLogger(__name__)

# Schemas 22 and 23 only add nullable fields. A format-1 schema-21 bundle has
# no value for either field; format-2 schema-22 predates expense trip links,
# while schema-23 carries them. Schema 24 adds avatar_bytes/avatar_mime/
# avatar_updated_at to accounts, a table the portable bundle format never
# carries at all, so each listed transition is lossless. Schema 25 adds
# nullable trips.start_label and trips.end_label; a bundle from any older
# schema simply has no value for either, so both default to null on import.
# Schemas 27 through 43 change no column a bundle carries: 27 deletes stored
# configuration dumps, 28 enforces row-level security, 29 adds invitations,
# 30 adds email challenges, 31 adds password reset challenges, 32 adds
# OIDC-only account methods and protected OIDC attempts, and 33 adds an
# account-scoped sign-out function and protected-proof cleanup. Schema 34 adds
# invitation metadata, 35 adds administrator recovery functions, and 36 adds
# account administration and audit state; 37 adds deletion lifecycle state.
# Schema 38 adds internal snap retry state, 39 adds import admission, and
# 40 adds protected logical storage accounting; 41 adds internal durable
# geocode retry and discovery state; 42 adds protected storage limits and raw
# replay receipts. Schema 43 adds accounts.display_name, a column of a table
# the bundle never carries. Schema 44 adds trip warning acknowledgements,
# which the bundle deliberately omits. Schema 45 only removes the
# single-account guard on accounts. Schema 46 makes protected storage limits
# optional and adds grant modes. Schema 47 adds the administrator storage
# limit editor functions. Schema 48 adds API grants, authentication state the
# bundle never carries. Schema 49 adds mobile authorization requests and
# codes, which it never carries either. Schema 50 adds the signed-in apps
# list function. Schema 51 adds create idempotency keys on trips and
# expenses, which the bundle leaves out.
# None changes the portable bundle.
# Keep the tuples explicit so a future migration never becomes cross-schema
# compatible merely because its version is adjacent.
_COMPATIBLE_SCHEMA_TRANSITIONS = {
    (1, 21, 29), (2, 22, 29), (2, 23, 29), (2, 24, 29), (2, 25, 29), (3, 26, 29),
    (3, 27, 29), (3, 28, 29), (3, 29, 29),
    (1, 21, 30), (2, 22, 30), (2, 23, 30), (2, 24, 30), (2, 25, 30),
    (3, 26, 30), (3, 27, 30), (3, 28, 30), (3, 29, 30), (3, 30, 30),
    (1, 21, 31), (2, 22, 31), (2, 23, 31), (2, 24, 31), (2, 25, 31),
    (3, 26, 31), (3, 27, 31), (3, 28, 31), (3, 29, 31), (3, 30, 31), (3, 31, 31),
    (1, 21, 32), (2, 22, 32), (2, 23, 32), (2, 24, 32), (2, 25, 32),
    (3, 26, 32), (3, 27, 32), (3, 28, 32), (3, 29, 32), (3, 30, 32),
    (3, 31, 32), (3, 32, 32),
    (1, 21, 33), (2, 22, 33), (2, 23, 33), (2, 24, 33), (2, 25, 33),
    (3, 26, 33), (3, 27, 33), (3, 28, 33), (3, 29, 33), (3, 30, 33),
    (3, 31, 33), (3, 32, 33), (3, 33, 33),
    (1, 21, 34), (2, 22, 34), (2, 23, 34), (2, 24, 34), (2, 25, 34),
    (3, 26, 34), (3, 27, 34), (3, 28, 34), (3, 29, 34), (3, 30, 34),
    (3, 31, 34), (3, 32, 34), (3, 33, 34), (3, 34, 34),
    (1, 21, 35), (2, 22, 35), (2, 23, 35), (2, 24, 35), (2, 25, 35),
    (3, 26, 35), (3, 27, 35), (3, 28, 35), (3, 29, 35), (3, 30, 35),
    (3, 31, 35), (3, 32, 35), (3, 33, 35), (3, 34, 35), (3, 35, 35),
    (1, 21, 36), (2, 22, 36), (2, 23, 36), (2, 24, 36), (2, 25, 36),
    (3, 26, 36), (3, 27, 36), (3, 28, 36), (3, 29, 36), (3, 30, 36),
    (3, 31, 36), (3, 32, 36), (3, 33, 36), (3, 34, 36), (3, 35, 36),
    (3, 36, 36),
    (1, 21, 37), (2, 22, 37), (2, 23, 37), (2, 24, 37), (2, 25, 37),
    (3, 26, 37), (3, 27, 37), (3, 28, 37), (3, 29, 37), (3, 30, 37),
    (3, 31, 37), (3, 32, 37), (3, 33, 37), (3, 34, 37), (3, 35, 37),
    (3, 36, 37), (3, 37, 37),
    (1, 21, 38), (2, 22, 38), (2, 23, 38), (2, 24, 38), (2, 25, 38),
    (3, 26, 38), (3, 27, 38), (3, 28, 38), (3, 29, 38), (3, 30, 38),
    (3, 31, 38), (3, 32, 38), (3, 33, 38), (3, 34, 38), (3, 35, 38),
    (3, 36, 38), (3, 37, 38), (3, 38, 38),
    (1, 21, 39), (2, 22, 39), (2, 23, 39), (2, 24, 39), (2, 25, 39),
    (3, 26, 39), (3, 27, 39), (3, 28, 39), (3, 29, 39), (3, 30, 39),
    (3, 31, 39), (3, 32, 39), (3, 33, 39), (3, 34, 39), (3, 35, 39),
    (3, 36, 39), (3, 37, 39), (3, 38, 39), (3, 39, 39),
    (1, 21, 40), (2, 22, 40), (2, 23, 40), (2, 24, 40), (2, 25, 40),
    (3, 26, 40), (3, 27, 40), (3, 28, 40), (3, 29, 40), (3, 30, 40),
    (3, 31, 40), (3, 32, 40), (3, 33, 40), (3, 34, 40), (3, 35, 40),
    (3, 36, 40), (3, 37, 40), (3, 38, 40), (3, 39, 40), (3, 40, 40),
    (1, 21, 41), (2, 22, 41), (2, 23, 41), (2, 24, 41), (2, 25, 41),
    (3, 26, 41), (3, 27, 41), (3, 28, 41), (3, 29, 41), (3, 30, 41),
    (3, 31, 41), (3, 32, 41), (3, 33, 41), (3, 34, 41), (3, 35, 41),
    (3, 36, 41), (3, 37, 41), (3, 38, 41), (3, 39, 41), (3, 40, 41),
    (3, 41, 41),
    (1, 21, 42), (2, 22, 42), (2, 23, 42), (2, 24, 42), (2, 25, 42),
    (3, 26, 42), (3, 27, 42), (3, 28, 42), (3, 29, 42), (3, 30, 42),
    (3, 31, 42), (3, 32, 42), (3, 33, 42), (3, 34, 42), (3, 35, 42),
    (3, 36, 42), (3, 37, 42), (3, 38, 42), (3, 39, 42), (3, 40, 42),
    (3, 41, 42), (3, 42, 42),
    (1, 21, 43), (2, 22, 43), (2, 23, 43), (2, 24, 43), (2, 25, 43),
    (3, 26, 43), (3, 27, 43), (3, 28, 43), (3, 29, 43), (3, 30, 43),
    (3, 31, 43), (3, 32, 43), (3, 33, 43), (3, 34, 43), (3, 35, 43),
    (3, 36, 43), (3, 37, 43), (3, 38, 43), (3, 39, 43), (3, 40, 43),
    (3, 41, 43), (3, 42, 43), (3, 43, 43),
    (1, 21, 44), (2, 22, 44), (2, 23, 44), (2, 24, 44), (2, 25, 44),
    (3, 26, 44), (3, 27, 44), (3, 28, 44), (3, 29, 44), (3, 30, 44),
    (3, 31, 44), (3, 32, 44), (3, 33, 44), (3, 34, 44), (3, 35, 44),
    (3, 36, 44), (3, 37, 44), (3, 38, 44), (3, 39, 44), (3, 40, 44),
    (3, 41, 44), (3, 42, 44), (3, 43, 44), (3, 44, 44),
    (1, 21, 45), (2, 22, 45), (2, 23, 45), (2, 24, 45), (2, 25, 45),
    (3, 26, 45), (3, 27, 45), (3, 28, 45), (3, 29, 45), (3, 30, 45),
    (3, 31, 45), (3, 32, 45), (3, 33, 45), (3, 34, 45), (3, 35, 45),
    (3, 36, 45), (3, 37, 45), (3, 38, 45), (3, 39, 45), (3, 40, 45),
    (3, 41, 45), (3, 42, 45), (3, 43, 45), (3, 44, 45), (3, 45, 45),
    (1, 21, 46), (2, 22, 46), (2, 23, 46), (2, 24, 46), (2, 25, 46),
    (3, 26, 46), (3, 27, 46), (3, 28, 46), (3, 29, 46), (3, 30, 46),
    (3, 31, 46), (3, 32, 46), (3, 33, 46), (3, 34, 46), (3, 35, 46),
    (3, 36, 46), (3, 37, 46), (3, 38, 46), (3, 39, 46), (3, 40, 46),
    (3, 41, 46), (3, 42, 46), (3, 43, 46), (3, 44, 46), (3, 45, 46),
    (3, 46, 46),
    (1, 21, 47), (2, 22, 47), (2, 23, 47), (2, 24, 47), (2, 25, 47),
    (3, 26, 47), (3, 27, 47), (3, 28, 47), (3, 29, 47), (3, 30, 47),
    (3, 31, 47), (3, 32, 47), (3, 33, 47), (3, 34, 47), (3, 35, 47),
    (3, 36, 47), (3, 37, 47), (3, 38, 47), (3, 39, 47), (3, 40, 47),
    (3, 41, 47), (3, 42, 47), (3, 43, 47), (3, 44, 47), (3, 45, 47),
    (3, 46, 47), (3, 47, 47),
    (1, 21, 48), (2, 22, 48), (2, 23, 48), (2, 24, 48), (2, 25, 48),
    (3, 26, 48), (3, 27, 48), (3, 28, 48), (3, 29, 48), (3, 30, 48),
    (3, 31, 48), (3, 32, 48), (3, 33, 48), (3, 34, 48), (3, 35, 48),
    (3, 36, 48), (3, 37, 48), (3, 38, 48), (3, 39, 48), (3, 40, 48),
    (3, 41, 48), (3, 42, 48), (3, 43, 48), (3, 44, 48), (3, 45, 48),
    (3, 46, 48), (3, 47, 48), (3, 48, 48),
    (1, 21, 49), (2, 22, 49), (2, 23, 49), (2, 24, 49), (2, 25, 49),
    (3, 26, 49), (3, 27, 49), (3, 28, 49), (3, 29, 49), (3, 30, 49),
    (3, 31, 49), (3, 32, 49), (3, 33, 49), (3, 34, 49), (3, 35, 49),
    (3, 36, 49), (3, 37, 49), (3, 38, 49), (3, 39, 49), (3, 40, 49),
    (3, 41, 49), (3, 42, 49), (3, 43, 49), (3, 44, 49), (3, 45, 49),
    (3, 46, 49), (3, 47, 49), (3, 48, 49), (3, 49, 49),
    (1, 21, 50), (2, 22, 50), (2, 23, 50), (2, 24, 50), (2, 25, 50),
    (3, 26, 50), (3, 27, 50), (3, 28, 50), (3, 29, 50), (3, 30, 50),
    (3, 31, 50), (3, 32, 50), (3, 33, 50), (3, 34, 50), (3, 35, 50),
    (3, 36, 50), (3, 37, 50), (3, 38, 50), (3, 39, 50), (3, 40, 50),
    (3, 41, 50), (3, 42, 50), (3, 43, 50), (3, 44, 50), (3, 45, 50),
    (3, 46, 50), (3, 47, 50), (3, 48, 50), (3, 49, 50), (3, 50, 50),
    (1, 21, 51), (2, 22, 51), (2, 23, 51), (2, 24, 51), (2, 25, 51),
    (3, 26, 51), (3, 27, 51), (3, 28, 51), (3, 29, 51), (3, 30, 51),
    (3, 31, 51), (3, 32, 51), (3, 33, 51), (3, 34, 51), (3, 35, 51),
    (3, 36, 51), (3, 37, 51), (3, 38, 51), (3, 39, 51), (3, 40, 51),
    (3, 41, 51), (3, 42, 51), (3, 43, 51), (3, 44, 51), (3, 45, 51),
    (3, 46, 51), (3, 47, 51), (3, 48, 51), (3, 49, 51), (3, 50, 51),
    (3, 51, 51),
    (1, 21, 52), (2, 22, 52), (2, 23, 52), (2, 24, 52), (2, 25, 52),
    (3, 26, 52), (3, 27, 52), (3, 28, 52), (3, 29, 52), (3, 30, 52),
    (3, 31, 52), (3, 32, 52), (3, 33, 52), (3, 34, 52), (3, 35, 52),
    (3, 36, 52), (3, 37, 52), (3, 38, 52), (3, 39, 52), (3, 40, 52),
    (3, 41, 52), (3, 42, 52), (3, 43, 52), (3, 44, 52), (3, 45, 52),
    (3, 46, 52), (3, 47, 52), (3, 48, 52), (3, 49, 52), (3, 50, 52),
    (3, 51, 52), (3, 52, 52),
}


class PortableImportError(Exception):
    """Carries a structured, JSON-able report to the route -- raised for
    every refused import (bad bundle, version mismatch, non-clean target, or
    an unexpected DB error after validation) so the route has one place to
    turn a failure into a response instead of reconstructing detail from a
    generic exception.
    """

    def __init__(self, error: str, detail: str, status_code: int = 409, **extra: Any):
        super().__init__(detail)
        self.error = error
        self.detail = detail
        self.status_code = status_code
        self.extra = extra

    def to_response(self) -> dict:
        return {"ok": False, "error": self.error, "detail": self.detail, **self.extra}


# ---------------------------------------------------------------------------
# Import: DB-facing validation and mutation
# ---------------------------------------------------------------------------

def _tag_rule_sort_key(row: dict) -> tuple:
    return (row["a_place"] or 0, row["a_kind"] or "", row["b_place"] or 0, row["b_kind"] or "", row["category"])


async def _check_clean_target(conn) -> dict:
    """Empty dict means clean. Otherwise, one entry per table that isn't
    in the state a freshly migrated instance would be in -- content-compared
    for vehicles/tag_rules/mileage_rates (not just counted), since a target
    could have zero *extra* rows but an edited seeded one.

    Rates are the one *one-directional* comparison: `_apply_import` deletes
    them before reinserting the bundle's, so what must not be destroyed is a
    row the account holds that the canonical set does not -- an edited year,
    or one created by the one-time `MILEAGE_RATE_<YEAR>` upgrade import.
    Canonical rows the account happens to be *missing* are not a conflict:
    the delete destroys nothing, and requiring exact equality would refuse an
    import on any account provisioned outside `bootstrap_first_account`, or
    after a future reference year existing accounts have not been given.
    points/stays are counted
    because either can survive an operator deleting the trips they produced,
    letting the next detector pass manufacture trips from them alongside the
    imported ledger; raw_messages is excluded because it cannot itself cause
    that.
    """
    conflicts: dict[str, dict] = {}
    for table in ("trips", "expenses", "odometer_readings", "places", "points", "stays", "trip_boundary_overrides"):
        cur = await conn.execute(f"SELECT count(*) FROM {table} WHERE account_id = %s", (account_id(conn),))
        count = (await cur.fetchone())[0]
        if count:
            conflicts[table] = {"count": count, "expected_count": 0}

    cur = await conn.execute(
        "SELECT count(*) FROM detector_state WHERE account_id = %s "
        "AND (last_run_at IS NOT NULL OR detector_version <> 0)", (account_id(conn),),
    )
    progressed = (await cur.fetchone())[0]
    if progressed:
        conflicts["detector_state"] = {"count": progressed, "expected_count": 0}

    cur = conn.cursor(row_factory=dict_row)
    await cur.execute("SELECT name, make, model, plate, is_default, active FROM vehicles WHERE account_id = %s", (account_id(conn),))
    vehicles = await cur.fetchall()
    if vehicles != [dict(SEEDED_VEHICLE)]:
        conflicts["vehicles"] = {
            "count": len(vehicles),
            "expected": "exactly one row: the migration-seeded default vehicle",
        }

    cur = conn.cursor(row_factory=dict_row)
    await cur.execute(
        "SELECT a_place, a_kind::text AS a_kind, b_place, b_kind::text AS b_kind, "
        " category::text AS category FROM tag_rules WHERE account_id = %s", (account_id(conn),)
    )
    rules = await cur.fetchall()
    expected_rules = [dict(r) for r in SEEDED_TAG_RULES]
    if sorted(rules, key=_tag_rule_sort_key) != sorted(expected_rules, key=_tag_rule_sort_key):
        conflicts["tag_rules"] = {
            "count": len(rules),
            "expected": "exactly the migration-seeded default rules",
        }

    # EXCEPT, so the comparison uses PostgreSQL numeric equality: a
    # hand-entered 0.70 and a seeded 0.7000 are the same rate.
    rate_columns = "year, rate_per_mi, rate_h2_per_mi, h2_start_month"
    cur = await conn.execute(
        "SELECT (SELECT count(*) FROM mileage_rates WHERE account_id = %s), "
        f"(SELECT count(*) FROM (SELECT {rate_columns} FROM mileage_rates "
        f"WHERE account_id = %s EXCEPT SELECT {rate_columns} "
        "FROM reference_mileage_rates) beyond_canonical)",
        (account_id(conn), account_id(conn)),
    )
    total, beyond_canonical = await cur.fetchone()
    if beyond_canonical:
        conflicts["mileage_rates"] = {
            "count": total,
            "expected": "no rate beyond this instance's canonical reference rates",
        }

    return conflicts


async def _insert_vehicles(conn, rows: list[dict]) -> dict[int, int]:
    id_map: dict[int, int] = {}
    for row in rows:
        cur = await conn.execute(
            "INSERT INTO vehicles (account_id, name, make, model, plate, is_default, active) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id",
            (account_id(conn), row["name"], row["make"], row["model"], row["plate"],
             row["is_default"], row["active"]),
        )
        id_map[row["$id"]] = (await cur.fetchone())[0]
    return id_map


async def _insert_places(conn, rows: list[dict]) -> dict[int, int]:
    id_map: dict[int, int] = {}
    for row in rows:
        cur = await conn.execute(
            "INSERT INTO places (account_id, name, kind, geom, radius_m) "
            "VALUES (%s, %s, %s, ST_SetSRID(ST_MakePoint(%s, %s), 4326)::geography, %s) RETURNING id",
            (account_id(conn), row["name"], row["kind"], row["lon"], row["lat"], row["radius_m"]),
        )
        id_map[row["$id"]] = (await cur.fetchone())[0]
    return id_map


async def _insert_many(conn, sql: str, params: list[tuple]) -> int:
    # executemany over one round trip instead of one execute() per row: a
    # multi-year ledger's trips/expenses/odometer_readings are thousands of
    # rows each, all inside one open transaction that also holds the import
    # advisory lock, so per-row round trips directly lengthen that lock's
    # window. An empty rows list is a safe no-op here (confirmed against
    # this project's installed psycopg): executemany's per-row loop simply
    # never runs, so no query is sent.
    cur = conn.cursor()
    await cur.executemany(sql, params)
    return len(params)


async def _insert_tag_rules(conn, rows: list[dict], place_id_map: dict[int, int]) -> int:
    params = [
        (
            account_id(conn),
            place_id_map[row["a_place"]] if row["a_place"] is not None else None,
            row["a_kind"],
            place_id_map[row["b_place"]] if row["b_place"] is not None else None,
            row["b_kind"],
            row["category"],
        )
        for row in rows
    ]
    return await _insert_many(
        conn,
        "INSERT INTO tag_rules (account_id, a_place, a_kind, b_place, b_kind, category) "
        "VALUES (%s, %s, %s, %s, %s, %s)",
        params,
    )


async def _upsert_mileage_rates(conn, rows: list[dict]) -> int:
    for row in rows:
        await conn.execute(
            "INSERT INTO mileage_rates (account_id, year, rate_per_mi, rate_h2_per_mi, h2_start_month) "
            "VALUES (%s, %s, %s, %s, %s) "
            "ON CONFLICT (account_id, year) DO UPDATE SET rate_per_mi = EXCLUDED.rate_per_mi, "
            "rate_h2_per_mi = EXCLUDED.rate_h2_per_mi, h2_start_month = EXCLUDED.h2_start_month, "
            "updated_at = now()",
            (account_id(conn), row["year"], row["rate_per_mi"], row["rate_h2_per_mi"], row["h2_start_month"]),
        )
    return len(rows)


async def _insert_trips(
    conn, rows: list[dict], vehicle_id_map: dict[int, int], place_id_map: dict[int, int]
) -> tuple[int, dict[int, int]]:
    # imported = true unconditionally: every trip in a bundle is by
    # definition unbacked by points in this instance (see
    # migrations/019_trip_imported.sql), whether its source is
    # 'detected' or 'manual' -- the column exists to keep the detector's
    # reconcile pass from treating it as stale and deleting it.
    params = [
        (
            account_id(conn), row["device"], row["source"], row["started_at"], row["ended_at"],
            row["distance_m"], row["has_gap"], row["category"], row["exclusion"],
            row["purpose"], row["notes"],
            vehicle_id_map[row["vehicle"]] if row["vehicle"] is not None else None,
            place_id_map[row["start_place"]] if row["start_place"] is not None else None,
            place_id_map[row["end_place"]] if row["end_place"] is not None else None,
            row["tag_source"], row["start_label"], row["end_label"],
        )
        for row in rows
    ]
    cur = conn.cursor()
    await cur.executemany(
        "INSERT INTO trips (account_id, device, source, started_at, ended_at, distance_m, has_gap, "
        " category, exclusion, purpose, notes, vehicle_id, start_place_id, end_place_id, "
        " tag_source, start_label, end_label, imported) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, true) "
        "RETURNING id",
        params,
        returning=True,
    )
    id_map: dict[int, int] = {}
    row_index = 0
    async for result in cur.results():
        id_map[rows[row_index]["$id"]] = (await result.fetchone())[0]
        row_index += 1
    return len(rows), id_map


async def _insert_expenses(
    conn, rows: list[dict], vehicle_id_map: dict[int, int], trip_id_map: dict[int, int]
) -> int:
    params = [
        (
            account_id(conn), vehicle_id_map[row["vehicle"]], row["incurred_on"], row["category"],
            row["amount"], row["treatment"], row["notes"],
            trip_id_map[row["trip"]] if row["trip"] is not None else None,
        )
        for row in rows
    ]
    return await _insert_many(
        conn,
        "INSERT INTO expenses (account_id, vehicle_id, incurred_on, category, amount, treatment, notes, trip_id) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
        params,
    )


async def _insert_odometer_readings(conn, rows: list[dict], vehicle_id_map: dict[int, int]) -> int:
    params = [
        (account_id(conn), vehicle_id_map[row["vehicle"]], row["recorded_at"], row["odometer_m"], row["note"])
        for row in rows
    ]
    return await _insert_many(
        conn,
        "INSERT INTO odometer_readings (account_id, vehicle_id, recorded_at, odometer_m, note) "
        "VALUES (%s, %s, %s, %s, %s)",
        params,
    )


async def _update_settings(conn, settings: dict) -> None:
    await conn.execute(
        "UPDATE account_settings SET auto_assign_default_vehicle = %s, "
        "display_tz = COALESCE(%s, display_tz), updated_at = now() WHERE account_id = %s",
        (settings["auto_assign_default_vehicle"], settings.get("display_tz"), account_id(conn)),
    )


async def _apply_import(conn, bundle: dict) -> dict:
    # Hold this account's detector/mutation exclusion through the whole import.
    await lock_detector(conn)

    target_schema_version = await _fetch_schema_version(conn)
    source_schema_version = bundle["schema_version"]
    transition = (
        bundle["format_version"], source_schema_version, target_schema_version
    )
    if transition not in _COMPATIBLE_SCHEMA_TRANSITIONS:
        raise PortableImportError(
            "schema_version_mismatch",
            f"Bundle schema_version {source_schema_version} is not compatible with this "
            f"instance's schema_version {target_schema_version}.",
        )

    # Every personal writer first holds a shared lock on its account row.
    # Upgrade this transaction's lock to exclude only this account's work
    # through the clean-target check and import commit.
    await conn.execute(
        "SELECT public.assert_import_account_exclusive(%s, %s)",
        (account_id(conn), conn.principal.auth_version),
    )
    conflicts = await _check_clean_target(conn)
    if conflicts:
        raise PortableImportError(
            "target_not_clean",
            "The target account already has data beyond the initial default "
            "state; import only supports a clean target.",
            conflicts=conflicts,
        )

    try:
        # The seeded default vehicle/tag_rules are replaced, never reused --
        # import always inserts fresh rows (see the id maps below) -- so the
        # rows they'd otherwise collide with (vehicles_one_default_idx; a
        # bundle that itself carries a "home <-> work" rule) have to go
        # first. Safe only because _check_clean_target just confirmed
        # nothing else in the target references them.
        await conn.execute("DELETE FROM tag_rules WHERE account_id = %s", (account_id(conn),))
        await conn.execute("DELETE FROM vehicles WHERE account_id = %s", (account_id(conn),))
        await conn.execute("DELETE FROM mileage_rates WHERE account_id = %s", (account_id(conn),))

        vehicle_id_map = await _insert_vehicles(conn, bundle["vehicles"])
        place_id_map = await _insert_places(conn, bundle["places"])
        tag_rule_count = await _insert_tag_rules(conn, bundle["tag_rules"], place_id_map)
        mileage_rate_count = await _upsert_mileage_rates(conn, bundle["mileage_rates"])
        trip_count, trip_id_map = await _insert_trips(
            conn, bundle["trips"], vehicle_id_map, place_id_map
        )
        expense_count = await _insert_expenses(
            conn, bundle["expenses"], vehicle_id_map, trip_id_map
        )
        odometer_count = await _insert_odometer_readings(
            conn, bundle["odometer_readings"], vehicle_id_map
        )
        await _update_settings(conn, bundle["settings"])
    except errors.Error as exc:
        # Structural/referential validation already ran in normalize_bundle;
        # reaching here means something DB-level slipped past it (e.g. two
        # vehicles both marked is_default). Logged in full server-side, but
        # not echoed to the caller -- same caution as auth.py's OAuthError
        # handling, even though a raw psycopg error is far less likely to
        # carry a secret than that one is.
        log.exception("portable import: insert failed after validation passed")
        raise PortableImportError(
            "insert_failed",
            f"Import failed while writing data ({type(exc).__name__}); the whole "
            "import was rolled back.",
        )

    return {
        "vehicles": len(vehicle_id_map), "places": len(place_id_map),
        "tag_rules": tag_rule_count, "mileage_rates": mileage_rate_count,
        "trips": trip_count, "expenses": expense_count,
        "odometer_readings": odometer_count,
    }
