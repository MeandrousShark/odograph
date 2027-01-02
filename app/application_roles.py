"""Managed identities and the role contract: who owns, reads and runs what.

The contract is data. TABLES gives every table in schema public a class, and
the maps below it hold what a table adds to or changes in that class. FUNCTIONS
has one line per function. `setup_database` applies both in the transaction
that migrates, and `validate_application_contract` checks the catalogs against
them without changing anything.
"""
from __future__ import annotations

import secrets
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import NamedTuple
from uuid import uuid4

from psycopg import errors, sql
from psycopg_pool import AsyncConnectionPool

from app.account_context import CONTROL_ROLE, MIGRATE_ROLE, RUNTIME_ROLE, check_runtime_privileges
from app.db import (
    FIRST_2_0_MIGRATION, ROLE_SETUP_ADVISORY_LOCK_KEY, SchemaPendingError, SchemaRefusedError, apply_migrations,
    check_database_schema, lock_migrations, migration_paths, pending_migrations, read_ledger, unapplied_migrations,
)
from app.role_setup import (
    ALL_ROLES, BOOTSTRAP_ROLE, ManagedRoleState, RolePools, RoleSetupError,
    _SafeConnection, _identities, disable_session_jit, _policy_expression, role_conninfo,
)

CONTRACT_VERSION = "ownership-activated-v1"
STATE_SCHEMA = "odograph_service"
CONTROL_POOL_MAX_SIZE = 5
RUNTIME_POOL_MAX_SIZE = 6

# What each class gives. The migrate role owns every table.
#   owned      one account's rows: forced row-level security, read and written by
#              the runtime role for its own account; charged to storage
#   protected  the same rows, read only by the runtime role
#   service    nothing for the runtime role; SERVICE_ROW_SECURITY says which
#              policies the table carries
#   control    instance state without row-level security, nothing for runtime
#   reference  shared rows without row-level security, read by the runtime role
# A table that needs more or less than its class has a line in TABLE_RIGHTS or
# COLUMN_RIGHTS. Nothing follows from a table's columns.
TABLES = {
    "raw_messages": "owned",
    "points": "owned",
    "stays": "owned",
    "trips": "owned",
    "detector_state": "owned",
    "places": "owned",
    "tag_rules": "owned",
    "geocode_cache": "owned",
    "trip_boundary_overrides": "owned",
    "vehicles": "owned",
    "mileage_rates": "owned",
    "odometer_readings": "owned",
    "expenses": "owned",
    "nudge_delivery_windows": "owned",
    "odometer_reminder_windows": "owned",
    "email_deliveries": "owned",
    "account_settings": "owned",
    "tracking_devices": "owned",
    "tracking_device_aliases": "owned",
    "ingest_credentials": "owned",
    "geocode_retry": "owned",
    "trip_warning_acks": "owned",
    "account_usage": "protected",
    "device_storage_envelopes": "protected",
    "geocode_discovery": "protected",
    "storage_grants": "protected",
    "email_challenges": "service",
    "api_grants": "service",
    "mobile_authorization_codes": "service",
    "storage_quota_baseline": "service",
    "raw_replay_receipts": "service",
    "oidc_identities": "service",
    "oidc_attempts": "service",
    "oidc_action_proofs": "service",
    "accounts": "control",
    "instance_state": "control",
    "invitations": "control",
    "account_security_audit": "control",
    "storage_policy": "control",
    "mobile_authorization_requests": "control",
    "schema_migrations": "reference",
    "reference_mileage_rates": "reference",
}


def tables_of(*classes: str) -> tuple[str, ...]:
    return tuple(table for table, kind in TABLES.items() if kind in classes)


READ = frozenset({"SELECT"})
WRITE = frozenset({"INSERT", "UPDATE", "DELETE"})
NONE = frozenset()
# {class: {role: rights}}; a role that is not listed has none.
CLASS_RIGHTS = {
    "owned": {RUNTIME_ROLE: READ | WRITE, BOOTSTRAP_ROLE: READ | {"DELETE"}},
    "protected": {RUNTIME_ROLE: READ},
    "service": {},
    "control": {},
    "reference": {RUNTIME_ROLE: READ},
}
# Rights on a whole table that replace those of its class.
TABLE_RIGHTS = {
    # Column by column, without the secret's hash.
    (RUNTIME_ROLE, "ingest_credentials"): WRITE,
    # First-account setup writes the defaults of a new account.
    (BOOTSTRAP_ROLE, "account_settings"): READ | {"INSERT", "DELETE"},
    (BOOTSTRAP_ROLE, "vehicles"): READ | {"INSERT", "DELETE"},
    (BOOTSTRAP_ROLE, "tag_rules"): READ | {"INSERT", "DELETE"},
    (BOOTSTRAP_ROLE, "mileage_rates"): READ | {"INSERT", "DELETE"},
    # Admission functions lock these rows.
    (BOOTSTRAP_ROLE, "ingest_credentials"): READ | {"UPDATE", "DELETE"},
    (BOOTSTRAP_ROLE, "tracking_devices"): READ | {"UPDATE", "DELETE"},
    (BOOTSTRAP_ROLE, "tracking_device_aliases"): READ | {"UPDATE", "DELETE"},
    (BOOTSTRAP_ROLE, "account_usage"): READ | {"DELETE"},
    (BOOTSTRAP_ROLE, "device_storage_envelopes"): READ | {"DELETE"},
    (BOOTSTRAP_ROLE, "geocode_discovery"): READ | {"DELETE"},
    (BOOTSTRAP_ROLE, "email_challenges"): READ | WRITE,
    (BOOTSTRAP_ROLE, "oidc_identities"): READ | {"INSERT", "DELETE"},
    (BOOTSTRAP_ROLE, "oidc_attempts"): READ | WRITE,
    (BOOTSTRAP_ROLE, "oidc_action_proofs"): READ | WRITE,
    (BOOTSTRAP_ROLE, "accounts"): READ | WRITE,
    (BOOTSTRAP_ROLE, "instance_state"): READ | {"UPDATE"},
    (BOOTSTRAP_ROLE, "invitations"): READ | WRITE,
    (BOOTSTRAP_ROLE, "account_security_audit"): READ | {"INSERT", "DELETE"},
    (BOOTSTRAP_ROLE, "reference_mileage_rates"): READ,
    (CONTROL_ROLE, "oidc_identities"): READ | WRITE,
    (CONTROL_ROLE, "accounts"): READ,
    (CONTROL_ROLE, "instance_state"): READ,
    (CONTROL_ROLE, "schema_migrations"): READ,
}
# Rights on single columns, beside any right on the whole table.
COLUMN_RIGHTS = {
    (RUNTIME_ROLE, "ingest_credentials", "SELECT"): (
        "public_id", "basic_username", "account_id", "tracking_device_id", "kind",
        "generation", "revoked_at", "created_at", "updated_at",
    ),
    (CONTROL_ROLE, "ingest_credentials", "SELECT"): (
        "public_id", "basic_username", "secret_hash", "account_id", "tracking_device_id",
        "kind", "generation", "revoked_at",
    ),
    (CONTROL_ROLE, "tracking_devices", "SELECT"): ("id", "account_id", "enabled", "generation", "revoked_at"),
    (CONTROL_ROLE, "accounts", "UPDATE"): (
        "updated_at", "avatar_bytes", "avatar_mime", "avatar_updated_at", "display_name",
    ),
}


class Policy(NamedTuple):
    role: str
    command: str
    using: str | None
    check: str | None


_OWN_ROWS = "account_id = NULLIF(current_setting('app.account_id'::text,true),''::text)::bigint"
OWN_ROWS = Policy(RUNTIME_ROLE, "ALL", _OWN_ROWS, _OWN_ROWS)
READ_OWN_ROWS = Policy(RUNTIME_ROLE, "SELECT", _OWN_ROWS, None)
# Every table with row-level security also has a writer policy for the migrate
# role and, where the bootstrap role has a right, one for that role.
CLASS_POLICIES = {
    "owned": {"account_isolation": OWN_ROWS},
    "protected": {"account_isolation": READ_OWN_ROWS},
}
# Every service table is listed: None is no row-level security, and otherwise
# these policies for the runtime role, which still has no right on the table.
SERVICE_ROW_SECURITY = {
    "email_challenges": {"account_isolation": OWN_ROWS},
    "api_grants": {"account_isolation": OWN_ROWS},
    "mobile_authorization_codes": {"account_isolation": OWN_ROWS},
    "storage_quota_baseline": {},
    "raw_replay_receipts": {},
    "oidc_identities": None,
    "oidc_attempts": None,
    "oidc_action_proofs": None,
}
# Sign-in and ingest find a credential before they know its account.
EXTRA_POLICIES = {
    "ingest_credentials": {"control_lookup": Policy(CONTROL_ROLE, "SELECT", "true", None)},
    "tracking_devices": {"control_lookup": Policy(CONTROL_ROLE, "SELECT", "true", None)},
}


@dataclass(frozen=True)
class TableEntry:
    """Everything the contract says about one table."""

    policies: dict[str, Policy] | None  # None: no row-level security
    rights: dict[str, frozenset[str]]
    columns: dict[tuple[str, str], tuple[str, ...]] = field(default_factory=dict)


def table_entry(table: str) -> TableEntry:
    kind = TABLES[table]
    rights = {role: TABLE_RIGHTS.get((role, table), CLASS_RIGHTS[kind].get(role, NONE))
              for role in (CONTROL_ROLE, RUNTIME_ROLE, BOOTSTRAP_ROLE)}
    policies = SERVICE_ROW_SECURITY[table] if kind == "service" else CLASS_POLICIES.get(kind)
    if policies is not None:
        policies = {**policies, **EXTRA_POLICIES.get(table, {}),
                    "migration_writer": Policy(MIGRATE_ROLE, "ALL", "true", "true")}
        if rights[BOOTSTRAP_ROLE]:
            policies["bootstrap_defaults"] = Policy(BOOTSTRAP_ROLE, "ALL", "true", "true")
    columns = {(role, privilege): names for (role, name, privilege), names in COLUMN_RIGHTS.items()
               if name == table}
    return TableEntry(policies, rights, columns)


# What a table's entry was before a migration that changes it on purpose, as
# (migration, table, entry). While that migration is pending, the check before
# migrating expects this entry, and the apply step removes the policies or the
# row-level security that only this entry has. Keep the rows of one table in
# migration order.
EARLIER_ENTRIES: tuple[tuple[int, str, TableEntry], ...] = ()

OWNED_TABLES = tables_of("owned")


def contract_entries() -> dict[str, TableEntry]:
    return {table: table_entry(table) for table in TABLES}


def entries_before(pending) -> dict[str, TableEntry]:
    """The entries a database has while these migrations are still pending."""
    entries = contract_entries()
    for migration, table, entry in reversed(EARLIER_ENTRIES):
        if migration in pending:
            entries[table] = entry
    return entries


SQL_DIR = Path(__file__).resolve().parents[1] / "scripts" / "sql"
# A change to one of these files ships with a migration: an upgraded install
# installs them only when it migrates. tests/test_role_contract.py enforces it.
FUNCTION_FILES = (
    "account_bootstrap.sql", "account_admission.sql", "tracking_admission.sql",
    "member_invitations.sql",
    "oidc_attempts.sql",
    "oidc_methods.sql",
    "account_lifecycle.sql",
)


class Function(NamedTuple):
    owner: str
    security_definer: bool
    caller: str  # the one role, beside the owner, that may execute it


# Signatures a migration dropped. One that exists again is refused.
RETIRED_FUNCTIONS = ("public.issue_member_invitation(bigint,text,text)",)

FUNCTIONS = {
    "public.bootstrap_first_account(text,text,text)": Function(BOOTSTRAP_ROLE, True, CONTROL_ROLE),
    "public.assert_account_active(bigint,bigint)": Function(BOOTSTRAP_ROLE, True, RUNTIME_ROLE),
    "public.assert_import_account_exclusive(bigint,bigint)": Function(MIGRATE_ROLE, True, RUNTIME_ROLE),
    "public.assert_tracking_credential(text,bigint,bigint,bigint,text)": Function(BOOTSTRAP_ROLE, True, RUNTIME_ROLE),
    "public.issue_member_invitation(bigint,bigint,text,text)": Function(BOOTSTRAP_ROLE, True, CONTROL_ROLE),
    "public.resend_member_invitation(bigint,bigint,bigint,text)": Function(BOOTSTRAP_ROLE, True, CONTROL_ROLE),
    "public.revoke_member_invitation(bigint,bigint,bigint)": Function(BOOTSTRAP_ROLE, True, CONTROL_ROLE),
    "public.list_member_invitations(bigint,bigint)": Function(BOOTSTRAP_ROLE, True, CONTROL_ROLE),
    "public.admit_member_invitation_send(bigint,bigint,bigint)": Function(BOOTSTRAP_ROLE, True, CONTROL_ROLE),
    "public.redeem_member_invitation(text,text,text)": Function(BOOTSTRAP_ROLE, True, CONTROL_ROLE),
    "public.redeem_oidc_member_invitation(text,text,text,text,text,text)": Function(BOOTSTRAP_ROLE, True, CONTROL_ROLE),
    "public.start_oidc_attempt(text,text,text,text,bigint,bigint,text,text,text)": Function(BOOTSTRAP_ROLE, True, CONTROL_ROLE),
    "public.consume_oidc_attempt(text,text,text,text,bigint,bigint)": Function(BOOTSTRAP_ROLE, True, CONTROL_ROLE),
    "public.finish_oidc_reauth(text,text,text,bigint,bigint,text,text,timestamptz)": Function(BOOTSTRAP_ROLE, True, CONTROL_ROLE),
    "public.consume_oidc_action_proof(bigint,bigint,text,text,text)": Function(BOOTSTRAP_ROLE, True, CONTROL_ROLE),
    "public.link_oidc_identity(bigint,bigint,text,text,text,text)": Function(BOOTSTRAP_ROLE, True, CONTROL_ROLE),
    "public.unlink_oidc_identity(bigint,bigint,text,text)": Function(BOOTSTRAP_ROLE, True, CONTROL_ROLE),
    "public.replace_account_password(bigint,bigint,text)": Function(BOOTSTRAP_ROLE, True, CONTROL_ROLE),
    "public.sign_out_account_everywhere(bigint,bigint)": Function(BOOTSTRAP_ROLE, True, CONTROL_ROLE),
    "public.issue_email_challenge(bigint,bigint,text,text,text)": Function(BOOTSTRAP_ROLE, True, CONTROL_ROLE),
    "public.revoke_email_challenge(bigint,text,text)": Function(BOOTSTRAP_ROLE, True, CONTROL_ROLE),
    "public.consume_email_challenge(bigint,bigint,text,text)": Function(BOOTSTRAP_ROLE, True, CONTROL_ROLE),
    "public.email_challenge_send_usable(bigint,bigint,text,text)": Function(BOOTSTRAP_ROLE, True, CONTROL_ROLE),
    "public.issue_password_reset(bigint,text,text,text)": Function(BOOTSTRAP_ROLE, True, CONTROL_ROLE),
    "public.issue_admin_password_reset(bigint,bigint,bigint,text)": Function(BOOTSTRAP_ROLE, True, CONTROL_ROLE),
    "public.revoke_password_reset(text)": Function(BOOTSTRAP_ROLE, True, CONTROL_ROLE),
    "public.password_reset_usable(text,boolean)": Function(BOOTSTRAP_ROLE, True, CONTROL_ROLE),
    "public.password_reset_send_usable(text,bigint,bigint)": Function(BOOTSTRAP_ROLE, True, CONTROL_ROLE),
    "public.consume_password_reset(text,text)": Function(BOOTSTRAP_ROLE, True, CONTROL_ROLE),
    "public.host_reset_password(bigint,text)": Function(BOOTSTRAP_ROLE, True, CONTROL_ROLE),
    "public.admin_set_account_enabled(bigint,bigint,bigint,boolean)": Function(BOOTSTRAP_ROLE, True, CONTROL_ROLE),
    "public.list_account_security_audit(bigint,bigint)": Function(BOOTSTRAP_ROLE, True, CONTROL_ROLE),
    "public.prune_account_security_audit()": Function(BOOTSTRAP_ROLE, True, CONTROL_ROLE),
    "public.admin_request_account_deletion(bigint,bigint,bigint,text,boolean)": Function(BOOTSTRAP_ROLE, True, CONTROL_ROLE),
    "public.admin_cancel_account_deletion(bigint,bigint,bigint)": Function(BOOTSTRAP_ROLE, True, CONTROL_ROLE),
    "public.admin_purge_account(bigint,bigint,bigint,text,boolean,text,text)": Function(BOOTSTRAP_ROLE, True, CONTROL_ROLE),
    "public.storage_charge_raw_messages(public.raw_messages)": Function(MIGRATE_ROLE, False, MIGRATE_ROLE),
    "public.storage_charge_points(public.points)": Function(MIGRATE_ROLE, False, MIGRATE_ROLE),
    "public.storage_charge_stays(public.stays)": Function(MIGRATE_ROLE, False, MIGRATE_ROLE),
    "public.storage_charge_trips(public.trips)": Function(MIGRATE_ROLE, False, MIGRATE_ROLE),
    "public.storage_charge_detector_state(public.detector_state)": Function(MIGRATE_ROLE, False, MIGRATE_ROLE),
    "public.storage_charge_places(public.places)": Function(MIGRATE_ROLE, False, MIGRATE_ROLE),
    "public.storage_charge_tag_rules(public.tag_rules)": Function(MIGRATE_ROLE, False, MIGRATE_ROLE),
    "public.storage_charge_geocode_cache(public.geocode_cache)": Function(MIGRATE_ROLE, False, MIGRATE_ROLE),
    "public.storage_charge_trip_boundary_overrides(public.trip_boundary_overrides)": Function(MIGRATE_ROLE, False, MIGRATE_ROLE),
    "public.storage_charge_vehicles(public.vehicles)": Function(MIGRATE_ROLE, False, MIGRATE_ROLE),
    "public.storage_charge_mileage_rates(public.mileage_rates)": Function(MIGRATE_ROLE, False, MIGRATE_ROLE),
    "public.storage_charge_odometer_readings(public.odometer_readings)": Function(MIGRATE_ROLE, False, MIGRATE_ROLE),
    "public.storage_charge_expenses(public.expenses)": Function(MIGRATE_ROLE, False, MIGRATE_ROLE),
    "public.storage_charge_nudge_delivery_windows(public.nudge_delivery_windows)": Function(MIGRATE_ROLE, False, MIGRATE_ROLE),
    "public.storage_charge_odometer_reminder_windows(public.odometer_reminder_windows)": Function(MIGRATE_ROLE, False, MIGRATE_ROLE),
    "public.storage_charge_email_deliveries(public.email_deliveries)": Function(MIGRATE_ROLE, False, MIGRATE_ROLE),
    "public.storage_charge_account_settings(public.account_settings)": Function(MIGRATE_ROLE, False, MIGRATE_ROLE),
    "public.storage_charge_tracking_devices(public.tracking_devices)": Function(MIGRATE_ROLE, False, MIGRATE_ROLE),
    "public.storage_charge_tracking_device_aliases(public.tracking_device_aliases)": Function(MIGRATE_ROLE, False, MIGRATE_ROLE),
    "public.storage_charge_ingest_credentials(public.ingest_credentials)": Function(MIGRATE_ROLE, False, MIGRATE_ROLE),
    "public.storage_account_init()": Function(MIGRATE_ROLE, True, MIGRATE_ROLE),
    "public.storage_apply_statement()": Function(MIGRATE_ROLE, True, MIGRATE_ROLE),
    "public.storage_row_account_guard()": Function(MIGRATE_ROLE, True, MIGRATE_ROLE),
    "public.storage_avatar_change()": Function(MIGRATE_ROLE, True, MIGRATE_ROLE),
    "public.storage_check_envelope()": Function(MIGRATE_ROLE, True, MIGRATE_ROLE),
    "public.storage_write_admission()": Function(MIGRATE_ROLE, True, MIGRATE_ROLE),
    "public.storage_envelope_metadata()": Function(MIGRATE_ROLE, True, MIGRATE_ROLE),
    "public.storage_expected_usage()": Function(MIGRATE_ROLE, True, MIGRATE_ROLE),
    "public.storage_expected_envelopes()": Function(MIGRATE_ROLE, True, MIGRATE_ROLE),
    "public.storage_usage_consistent()": Function(MIGRATE_ROLE, True, MIGRATE_ROLE),
    "public.reconcile_storage_usage()": Function(MIGRATE_ROLE, True, MIGRATE_ROLE),
    "public.storage_charge_geocode_retry(public.geocode_retry)": Function(MIGRATE_ROLE, False, MIGRATE_ROLE),
    "public.storage_charge_geocode_discovery(public.geocode_discovery)": Function(MIGRATE_ROLE, False, MIGRATE_ROLE),
    "public.geocode_trip_generation()": Function(MIGRATE_ROLE, True, MIGRATE_ROLE),
    "public.geocode_device_generation()": Function(MIGRATE_ROLE, True, MIGRATE_ROLE),
    "public.geocode_endpoint_intents()": Function(MIGRATE_ROLE, True, MIGRATE_ROLE),
    "public.geocode_account_init()": Function(MIGRATE_ROLE, True, MIGRATE_ROLE),
    "public.geocode_record_coordinate_turn(bigint)": Function(MIGRATE_ROLE, True, RUNTIME_ROLE),
    "public.geocode_discover_page(bigint)": Function(MIGRATE_ROLE, True, RUNTIME_ROLE),
    "public.geocode_representative_source(bigint,numeric,numeric)": Function(MIGRATE_ROLE, True, RUNTIME_ROLE),
    "public.storage_charge_raw_replay_receipts(public.raw_replay_receipts)": Function(MIGRATE_ROLE, False, MIGRATE_ROLE),
    "public.storage_grant_account()": Function(MIGRATE_ROLE, True, MIGRATE_ROLE),
    "public.storage_capture_quota_baseline()": Function(MIGRATE_ROLE, True, MIGRATE_ROLE),
    "public.storage_check_ceiling()": Function(MIGRATE_ROLE, True, MIGRATE_ROLE),
    "public.storage_find_replay(bigint,text,text,bytea,text)": Function(MIGRATE_ROLE, True, RUNTIME_ROLE),
    "public.storage_record_replay(bigint,bigint,text,text)": Function(MIGRATE_ROLE, True, RUNTIME_ROLE),
    "public.storage_configure_limits(bigint,bigint,bigint,bigint,bigint)": Function(MIGRATE_ROLE, True, MIGRATE_ROLE),
    "public.storage_instance_status()": Function(MIGRATE_ROLE, True, CONTROL_ROLE),
    "public.storage_geocode_room(bigint,bigint)": Function(MIGRATE_ROLE, True, MIGRATE_ROLE),
    "public.geocode_refresh_capacity_pause(bigint)": Function(MIGRATE_ROLE, True, RUNTIME_ROLE),
    "public.geocode_record_capacity_pause(bigint)": Function(MIGRATE_ROLE, True, RUNTIME_ROLE),
    "public.storage_charge_trip_warning_acks(public.trip_warning_acks)": Function(MIGRATE_ROLE, False, MIGRATE_ROLE),
    "public.storage_set_account_grant(bigint,bigint,bigint,text,bigint)": Function(MIGRATE_ROLE, True, CONTROL_ROLE),
    "public.storage_list_account_grants(bigint,bigint)": Function(MIGRATE_ROLE, True, CONTROL_ROLE),
    "public.api_grant_create(bigint,bigint,text,text,text,text,text)": Function(MIGRATE_ROLE, True, CONTROL_ROLE),
    "public.api_grant_refresh(text,text,text)": Function(MIGRATE_ROLE, True, CONTROL_ROLE),
    "public.api_grant_authenticate(text)": Function(MIGRATE_ROLE, True, CONTROL_ROLE),
    "public.api_grant_revoke(bigint,text)": Function(MIGRATE_ROLE, True, CONTROL_ROLE),
    "public.mobile_authorization_start(text,text,text,text,text,text,text,text)": Function(MIGRATE_ROLE, True, CONTROL_ROLE),
    "public.mobile_authorization_live(text)": Function(MIGRATE_ROLE, True, CONTROL_ROLE),
    "public.mobile_authorization_review(text,bigint,bigint)": Function(MIGRATE_ROLE, True, CONTROL_ROLE),
    "public.mobile_authorization_approve(text,bigint,bigint,text)": Function(MIGRATE_ROLE, True, CONTROL_ROLE),
    "public.mobile_authorization_deny(text,bigint,bigint)": Function(MIGRATE_ROLE, True, CONTROL_ROLE),
    "public.mobile_authorization_code_consume(text)": Function(MIGRATE_ROLE, True, CONTROL_ROLE),
    "public.api_grant_list(bigint)": Function(MIGRATE_ROLE, True, CONTROL_ROLE),
}
# Functions carry this setting so a caller cannot put its own objects in their way.
FUNCTION_SETTINGS = ["search_path=pg_catalog, pg_temp"]
# A restore adds the minimum plus a random part below the spread.
RESTORE_AUTH_VERSION_STEP = 1_000_000_000
RESTORE_AUTH_VERSION_SPREAD = 2**48
PRIVILEGES = ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER")
SEQUENCE_PRIVILEGES = ("USAGE", "SELECT", "UPDATE")
STATE_TABLES = ("managed_role_state", "recovery_metadata")


def _require(ok: bool) -> None:
    if not ok:
        raise RoleSetupError("application database security contract mismatch")


class _RolesUsedElsewhere(RoleSetupError):
    pass


class ContractMismatch(RoleSetupError):
    """A named security-contract drift. The message is always safe to log."""


class RoleStateMissingError(RoleSetupError):
    def __init__(self, repaired_by_1x: bool):
        remedy = "Restore a backup"
        if repaired_by_1x:
            remedy += ", or start the newest 1.x release on this database once and then upgrade again"
        super().__init__(
            "the database has been set up before, but its managed role state (schema odograph_service) is "
            f"missing or incomplete. Nothing was changed. {remedy}")


def _require_contract(ok: bool, cause: str) -> None:
    if not ok:
        raise ContractMismatch(f"application database security contract mismatch: {cause}")


async def _check_contract_functions_exist(conn, signatures) -> None:
    cur = await conn.execute(
        "SELECT signature FROM unnest(%s::text[]) signature "
        "WHERE to_regprocedure(signature) IS NULL", (list(signatures),))
    missing = [row[0] for row in await cur.fetchall()]
    _require_contract(not missing, f"missing contract function: {missing}")


async def _check_role_database_ownership(conn) -> None:
    """Fixed cluster identities may belong to only this installation."""
    cur = await conn.execute(
        "WITH managed AS (SELECT oid FROM pg_roles WHERE rolname=ANY(%s)), "
        "here AS (SELECT oid FROM pg_database WHERE datname=current_database()) "
        "SELECT EXISTS (SELECT 1 FROM pg_shdepend d "
        "WHERE d.refclassid='pg_authid'::regclass AND d.refobjid IN (SELECT oid FROM managed) "
        "AND d.dbid<>0 AND d.dbid<>(SELECT oid FROM here)) "
        "OR EXISTS (SELECT 1 FROM pg_database d WHERE d.oid<>(SELECT oid FROM here) "
        "AND (d.datdba IN (SELECT oid FROM managed) OR EXISTS "
        "(SELECT 1 FROM aclexplode(d.datacl) a WHERE a.grantee IN (SELECT oid FROM managed) "
        "OR a.grantor IN (SELECT oid FROM managed)))) "
        "OR EXISTS (SELECT 1 FROM pg_db_role_setting s WHERE s.setdatabase<>0 "
        "AND s.setdatabase<>(SELECT oid FROM here) AND s.setrole IN (SELECT oid FROM managed))",
        (list(ALL_ROLES),),
    )
    if (await cur.fetchone())[0]:
        raise _RolesUsedElsewhere(
            "managed Odograph roles are used by another database; use a separate PostgreSQL cluster"
        )


async def _sequences(conn, tables):
    cur = await conn.execute(
        "SELECT t.relname,s.relname FROM pg_class s JOIN pg_depend d ON d.objid=s.oid "
        "JOIN pg_class t ON t.oid=d.refobjid JOIN pg_namespace n ON n.oid=t.relnamespace "
        "WHERE s.relkind='S' AND n.nspname='public' AND t.relname=ANY(%s) "
        "AND d.deptype IN ('a','i')", (list(tables),))
    return await cur.fetchall()


async def _load_state(conn) -> ManagedRoleState:
    cur = await conn.execute(
        "SELECT current_database(),installation_id,contract_version,owner_role,"
        "runtime_password,control_password FROM odograph_service.managed_role_state WHERE id=1"
    )
    row = await cur.fetchone()
    _require_contract(row is not None and row[2:4] == (CONTRACT_VERSION, MIGRATE_ROLE),
                      "managed role state version or owner")
    _require(all(isinstance(value, str) and len(value) >= 32 for value in row[4:]))
    return ManagedRoleState(*row)


async def _apply_contract(conn, pending) -> None:
    """Install the function files and set every owner, policy and grant.

    `pending` are the migrations this transaction applied: a policy or row-level
    security that one of them retires is removed. Any other policy outside the
    contract stays, for the validation to refuse.

    Repeating it changes nothing. It never runs on its own: a start that
    migrated nothing only validates, so drift is refused and not repaired.
    """
    entries = contract_entries()
    await _check_relation_set(conn, entries)
    database = sql.Identifier(conn.info.dbname)
    await conn.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")
    await conn.execute("GRANT USAGE,CREATE ON SCHEMA public TO odograph_migrate")
    await conn.execute(sql.SQL("REVOKE CREATE ON DATABASE {} FROM PUBLIC").format(database))
    for role in (CONTROL_ROLE, RUNTIME_ROLE, BOOTSTRAP_ROLE):
        ident = sql.Identifier(role)
        await conn.execute(sql.SQL("REVOKE ALL ON DATABASE {} FROM {}").format(database, ident))
        await conn.execute(sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(database, ident))
        await conn.execute(sql.SQL("REVOKE ALL ON SCHEMA public FROM {}").format(ident))
        await conn.execute(sql.SQL("GRANT USAGE ON SCHEMA public TO {}").format(ident))
    await conn.execute("ALTER SCHEMA odograph_service OWNER TO odograph_migrate")
    await conn.execute("REVOKE ALL ON SCHEMA odograph_service FROM PUBLIC")
    before = entries_before(pending)
    for table, entry in entries.items():
        await _apply_entry(conn, table, entry, before[table])
    for table, sequence in await _sequences(conn, entries):
        ident = sql.Identifier("public", sequence)
        await conn.execute(sql.SQL("REVOKE ALL ON SEQUENCE {} FROM PUBLIC,odograph_control,odograph_runtime,odograph_bootstrap").format(ident))
        for role, rights in entries[table].rights.items():
            if "INSERT" in rights:
                await conn.execute(sql.SQL("GRANT USAGE ON SEQUENCE {} TO {}").format(ident, sql.Identifier(role)))
    await _apply_functions(conn)
    for table in STATE_TABLES:
        ident = sql.Identifier(STATE_SCHEMA, table)
        await conn.execute(sql.SQL("ALTER TABLE {} OWNER TO odograph_migrate").format(ident))
        await conn.execute(sql.SQL("REVOKE ALL ON {} FROM PUBLIC,odograph_control,odograph_runtime,odograph_bootstrap").format(ident))
    await conn.execute("GRANT USAGE ON SCHEMA odograph_service TO odograph_control,odograph_runtime")
    await conn.execute("GRANT SELECT ON odograph_service.recovery_metadata TO odograph_control,odograph_runtime")


async def _apply_entry(conn, table, entry, earlier) -> None:
    ident = sql.Identifier("public", table)
    await conn.execute(sql.SQL("ALTER TABLE {} OWNER TO odograph_migrate").format(ident))
    await conn.execute(sql.SQL("REVOKE ALL ON {} FROM PUBLIC").format(ident))
    for role, rights in entry.rights.items():
        # This also takes back every right on a single column.
        await conn.execute(sql.SQL("REVOKE ALL ON {} FROM {}").format(ident, sql.Identifier(role)))
        if rights:
            await conn.execute(sql.SQL("GRANT {} ON {} TO {}").format(
                sql.SQL(",".join(sorted(rights))), ident, sql.Identifier(role)))
    for (role, privilege), columns in entry.columns.items():
        await conn.execute(sql.SQL("GRANT {} ({}) ON {} TO {}").format(
            sql.SQL(privilege), sql.SQL(",").join(map(sql.Identifier, columns)), ident, sql.Identifier(role)))
    for name in sorted(set(earlier.policies or ()) - set(entry.policies or ())):
        await conn.execute(sql.SQL("DROP POLICY IF EXISTS {} ON {}").format(sql.Identifier(name), ident))
    if entry.policies is None:
        if earlier.policies is not None:
            await conn.execute(sql.SQL("ALTER TABLE {} NO FORCE ROW LEVEL SECURITY").format(ident))
            await conn.execute(sql.SQL("ALTER TABLE {} DISABLE ROW LEVEL SECURITY").format(ident))
        return
    await conn.execute(sql.SQL("ALTER TABLE {} ENABLE ROW LEVEL SECURITY").format(ident))
    await conn.execute(sql.SQL("ALTER TABLE {} FORCE ROW LEVEL SECURITY").format(ident))
    for name, (role, command, using, check) in entry.policies.items():
        await conn.execute(sql.SQL("DROP POLICY IF EXISTS {} ON {}").format(sql.Identifier(name), ident))
        statement = sql.SQL("CREATE POLICY {} ON {} FOR {} TO {}").format(
            sql.Identifier(name), ident, sql.SQL(command), sql.Identifier(role))
        if using is not None:
            statement += sql.SQL(" USING ({})").format(sql.SQL(using))
        if check is not None:
            statement += sql.SQL(" WITH CHECK ({})").format(sql.SQL(check))
        await conn.execute(statement)


async def _apply_functions(conn) -> None:
    for filename in FUNCTION_FILES:
        await conn.execute((SQL_DIR / filename).read_text())
    await _check_contract_functions_exist(conn, FUNCTIONS)
    # PostgreSQL lets everyone execute a new function, and a restore without
    # privileges makes every function new.
    cur = await conn.execute(
        "SELECT p.oid::regprocedure::text FROM pg_proc p WHERE p.pronamespace='public'::regnamespace "
        "AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.classid='pg_proc'::regclass "
        "AND d.objid=p.oid AND d.deptype='e')")
    for (signature,) in await cur.fetchall():
        await conn.execute(sql.SQL("REVOKE ALL ON ROUTINE {} FROM PUBLIC").format(sql.SQL(signature)))
    for signature, function in FUNCTIONS.items():
        await conn.execute(sql.SQL("ALTER FUNCTION {} OWNER TO {}").format(
            sql.SQL(signature), sql.Identifier(function.owner)))
        others = [role for role in ALL_ROLES if role != function.owner]
        await conn.execute(sql.SQL("REVOKE ALL ON FUNCTION {} FROM {}").format(
            sql.SQL(signature), sql.SQL(",").join(map(sql.Identifier, others))))
        await conn.execute(sql.SQL("GRANT EXECUTE ON FUNCTION {} TO {}").format(
            sql.SQL(signature), sql.Identifier(function.caller)))


async def _revoke_restored_security_state(conn) -> None:
    """A restore rolls credentials and auth_version back while SESSION_SECRET
    is unchanged, so a cookie revoked after the backup would validate again.
    End every session and revoke outstanding invitations and challenges,
    including password resets, in the same transaction as role recovery.
    Older archives may predate either lifecycle table.

    Versions issued after the backup may already be higher than the restored
    value, so one increment could revive a later-revoked cookie. The large
    step moves past any version a real account could have reached since. Its
    random part gives two restores of one archive different versions, so a
    session from one does not work after the other.
    """
    step = RESTORE_AUTH_VERSION_STEP + secrets.randbelow(RESTORE_AUTH_VERSION_SPREAD)
    await conn.execute(
        "UPDATE public.accounts SET auth_version = auth_version + %s", (step,))
    for table in ("invitations", "email_challenges"):
        cur = await conn.execute("SELECT to_regclass(%s)", ("public." + table,))
        if (await cur.fetchone())[0] is not None:
            await conn.execute(sql.SQL(
                "UPDATE {} SET revoked_at = pg_catalog.clock_timestamp() "
                "WHERE consumed_at IS NULL AND revoked_at IS NULL"
            ).format(sql.Identifier("public", table)))
    for table in ("oidc_attempts", "oidc_action_proofs",
                  "mobile_authorization_requests", "mobile_authorization_codes"):
        cur = await conn.execute("SELECT to_regclass(%s)", ("public." + table,))
        if (await cur.fetchone())[0] is not None:
            await conn.execute(sql.SQL("DELETE FROM {}").format(sql.Identifier("public", table)))


async def validate_application_contract(conn, state: ManagedRoleState) -> None:
    """Refuse any difference from the contract, and fix none.

    Only for a database with every known migration. It needs no right beyond
    those of the restricted roles, so a running app can repeat it.
    """
    entries = contract_entries()
    await _check_relation_set(conn, entries)
    await _check_contract_functions_exist(conn, FUNCTIONS)
    await _check_retired_functions(conn)
    await _check_other_definer_functions(conn)
    await _check_roles(conn, state)
    await _check_grantees(conn, entries, FUNCTIONS)
    await _check_tables(conn, entries)
    await _check_rights(conn, entries, FUNCTIONS)
    await _validate_storage_triggers(conn)
    await _check_function_definitions(conn)


async def _validate_before_migrating(conn, state: ManagedRoleState, pending) -> None:
    """Refuse drift on what the database and the contract both hold, before
    migrations and the apply step would change or hide it. A table that a
    pending migration adds or drops is in only one of them."""
    relations = await _relations(conn)
    entries = {table: entry for table, entry in entries_before(pending).items() if table in relations}
    await _check_roles(conn, state)
    await _check_grantees(conn, entries, {})
    await _check_tables(conn, entries)
    await _check_rights(conn, entries, {})


async def _relations(conn) -> dict[str, tuple]:
    cur = await conn.execute(
        "SELECT c.relname,pg_get_userbyid(c.relowner),c.relrowsecurity,c.relforcerowsecurity "
        "FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
        "WHERE n.nspname='public' AND c.relkind IN ('r','p','v','m','f') "
        "AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.objid=c.oid AND d.deptype='e')")
    return {row[0]: tuple(row[1:]) for row in await cur.fetchall()}


async def _check_relation_set(conn, entries) -> None:
    found = set(await _relations(conn))
    _require_contract(found == set(entries),
        f"relation set: unexpected {sorted(found - set(entries))} missing {sorted(set(entries) - found)}")


async def _check_tables(conn, entries) -> None:
    """The owner, row-level security flags and policies of each table, and no
    policy on a table that belongs to an extension."""
    relations = await _relations(conn)
    bad_relations = sorted(
        table for table, entry in entries.items()
        if relations.get(table) != (MIGRATE_ROLE, entry.policies is not None, entry.policies is not None))
    _require_contract(not bad_relations, f"relation ownership or RLS flags: {bad_relations}")
    cur = await conn.execute(
        "SELECT tablename,policyname,roles,cmd,qual,with_check,permissive FROM pg_policies "
        "WHERE schemaname='public' AND (tablename=ANY(%s) OR tablename IN "
        "(SELECT c.relname FROM pg_class c JOIN pg_depend d ON d.classid='pg_class'::regclass AND d.objid=c.oid "
        "WHERE c.relnamespace='public'::regnamespace AND d.deptype='e'))", (list(entries),))
    rows = await cur.fetchall()
    expected = {(table, name): policy for table, entry in entries.items()
                for name, policy in (entry.policies or {}).items()}
    found_policies = {(row[0], row[1]) for row in rows}
    _require_contract(found_policies == set(expected),
        f"policy set: unexpected {sorted(found_policies - set(expected))} missing {sorted(set(expected) - found_policies)}")
    for table, name, roles, command, using, check, permissive in rows:
        policy = expected[table, name]
        _require_contract(roles == [policy.role] and command == policy.command and permissive == "PERMISSIVE",
            f"policy set: {table}.{name}")
        _require_contract(_policy_expression(using) == _policy_expression(policy.using),
            f"policy set: {table}.{name} using expression")
        _require_contract(_policy_expression(check) == _policy_expression(policy.check),
            f"policy set: {table}.{name} check expression")


async def _check_retired_functions(conn) -> None:
    cur = await conn.execute(
        "SELECT signature FROM unnest(%s::text[]) signature WHERE to_regprocedure(signature) IS NOT NULL",
        (list(RETIRED_FUNCTIONS),))
    found = [row[0] for row in await cur.fetchall()]
    _require_contract(not found, f"retired function: {found}")


async def _check_other_definer_functions(conn) -> None:
    cur = await conn.execute(
        "SELECT p.oid::regprocedure::text FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace "
        "WHERE p.prosecdef AND p.oid <> ALL(%s::regprocedure[]) "
        "AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.classid='pg_proc'::regclass "
        "AND d.objid=p.oid AND d.deptype='e') "
        "AND EXISTS (SELECT 1 FROM unnest(%s::text[]) role_name "
        "WHERE has_schema_privilege(role_name,n.oid,'USAGE') "
        "AND has_function_privilege(role_name,p.oid,'EXECUTE'))",
        (list(FUNCTIONS), [CONTROL_ROLE, RUNTIME_ROLE]),
    )
    extra_functions = [row[0] for row in await cur.fetchall()]
    _require_contract(not extra_functions, f"extra security-definer function: {extra_functions}")


async def _check_function_definitions(conn) -> None:
    cur = await conn.execute(
        "SELECT s.signature,pg_get_userbyid(p.proowner),p.prosecdef,p.proconfig "
        "FROM unnest(%s::text[]) s(signature) JOIN pg_proc p ON p.oid=to_regprocedure(s.signature)",
        (list(FUNCTIONS),))
    definitions = {row[0]: row[1:] for row in await cur.fetchall()}
    for signature, function in FUNCTIONS.items():
        _require_contract(
            definitions.get(signature) == (function.owner, function.security_definer, FUNCTION_SETTINGS),
            f"function definition: {signature}")


async def _check_roles(conn, state: ManagedRoleState) -> None:
    cur = await conn.execute("SELECT contract_version,owner_role,installation_id FROM odograph_service.recovery_metadata WHERE id=1")
    _require_contract(await cur.fetchone() == (state.contract_version, MIGRATE_ROLE, state.installation_id), "recovery metadata")
    cur = await conn.execute(
        "SELECT rolname,rolsuper,rolbypassrls,rolcreatedb,rolcreaterole,rolreplication,rolcanlogin "
        "FROM pg_roles WHERE rolname=ANY(%s)", (list(ALL_ROLES),))
    rows = await cur.fetchall()
    found_roles = {row[0] for row in rows}
    _require_contract(found_roles == set(ALL_ROLES),
        f"role attributes: missing {sorted(set(ALL_ROLES) - found_roles)}")
    bad_roles = [row[0] for row in rows if list(row[1:]) != [False]*5 + [row[0] in (CONTROL_ROLE, RUNTIME_ROLE)]]
    _require_contract(not bad_roles, f"role attributes: {bad_roles}")
    cur = await conn.execute(
        "SELECT rolname FROM pg_roles WHERE rolname=ANY(%s) AND (oid IN (SELECT member FROM pg_auth_members) "
        "OR oid IN (SELECT roleid FROM pg_auth_members))", (list(ALL_ROLES),))
    memberships = [row[0] for row in await cur.fetchall()]
    _require_contract(not memberships, f"role membership: {memberships}")
    cur = await conn.execute(
        "SELECT r.rolname FROM pg_db_role_setting s JOIN pg_roles r ON r.oid=s.setrole WHERE r.rolname=ANY(%s)",
        (list(ALL_ROLES),))
    overrides = [row[0] for row in await cur.fetchall()]
    _require_contract(not overrides, f"role attributes: per-database overrides for {overrides}")


async def _check_grantees(conn, entries, functions) -> None:
    """No right for PUBLIC or for a role Odograph does not manage, and none that
    its holder could pass on."""
    cur = await conn.execute(
        "WITH objects AS ("
        " SELECT c.relname AS name,c.relowner AS owner,c.relacl AS acl FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
        " WHERE (n.nspname='public' AND c.relname=ANY(%s)) OR n.nspname='odograph_service'"
        " UNION ALL SELECT c.relname||'.'||a.attname,c.relowner,a.attacl FROM pg_attribute a JOIN pg_class c ON c.oid=a.attrelid "
        " JOIN pg_namespace n ON n.oid=c.relnamespace WHERE (n.nspname='public' AND c.relname=ANY(%s)) OR n.nspname='odograph_service'"
        " UNION ALL SELECT s.relname,s.relowner,s.relacl FROM pg_class s "
        " JOIN pg_namespace sn ON sn.oid=s.relnamespace "
        " JOIN pg_depend d ON d.objid=s.oid AND d.deptype IN ('a','i') "
        " JOIN pg_class t ON t.oid=d.refobjid JOIN pg_namespace tn ON tn.oid=t.relnamespace "
        " WHERE s.relkind='S' AND sn.nspname='public' AND tn.nspname='public' AND t.relname=ANY(%s)"
        " UNION ALL SELECT p.oid::regprocedure::text,p.proowner,p.proacl FROM pg_proc p "
        " WHERE p.oid=ANY(%s::regprocedure[]))"
        " SELECT DISTINCT o.name FROM objects o CROSS JOIN LATERAL aclexplode(o.acl) x"
        " WHERE x.grantee=0 OR x.grantee NOT IN (SELECT oid FROM pg_roles WHERE rolname=ANY(%s))"
        " OR (x.is_grantable AND x.grantee<>o.owner)",
        (list(entries), list(entries), list(entries), list(functions), list(ALL_ROLES)))
    extra_grants = [row[0] for row in await cur.fetchall()]
    _require_contract(not extra_grants, f"table/column/sequence/function privilege: unexpected grant on {extra_grants}")


async def _check_rights(conn, entries, functions) -> None:
    """What each managed role can really do, including through PUBLIC."""
    # Effective rights are fetched once per kind, then checked object by object.
    roles = (CONTROL_ROLE, RUNTIME_ROLE, BOOTSTRAP_ROLE)
    effective = await _effective_rights(conn, roles, entries, functions)
    for role in roles:
        _require_contract(effective.database.get(role) == (False, False), f"database or schema privilege: {role}")
        for table, entry in entries.items():
            rights = entry.rights[role]
            bad_privileges = [privilege for privilege in PRIVILEGES
                              if effective.table.get((role, table, privilege)) != (privilege in rights)]
            _require_contract(not bad_privileges, f"table privilege: {role} public.{table} {bad_privileges}")
            columns = effective.column.get((role, table))
            _require_contract(bool(columns), f"column privilege: {role} public.{table} missing")
            bad_columns = [(column, privilege) for column, privilege, allowed in columns
                           if allowed != (privilege in rights or column in entry.columns.get((role, privilege), ()))]
            _require_contract(not bad_columns, f"column privilege: {role} public.{table} {bad_columns}")
        for table, sequence in effective.sequences:
            bad_privileges = [privilege for privilege in SEQUENCE_PRIVILEGES
                              if effective.sequence.get((role, sequence, privilege))
                              != (privilege == "USAGE" and "INSERT" in entries[table].rights[role])]
            _require_contract(not bad_privileges, f"sequence privilege: {role} public.{sequence} {bad_privileges}")
        for table in sorted({*STATE_TABLES, *(name for _, name in effective.state_column)}):
            rights = {"SELECT"} if table == "recovery_metadata" and role in (RUNTIME_ROLE, CONTROL_ROLE) else NONE
            bad_privileges = [privilege for privilege in PRIVILEGES
                              if effective.state.get((role, table, privilege)) != (privilege in rights)]
            _require_contract(not bad_privileges, f"table privilege: {role} {STATE_SCHEMA}.{table} {bad_privileges}")
            columns = effective.state_column.get((role, table))
            _require_contract(bool(columns), f"column privilege: {role} {STATE_SCHEMA}.{table} missing")
            bad_columns = [(column, privilege) for column, privilege, allowed in columns
                           if allowed != (privilege in rights)]
            _require_contract(not bad_columns, f"column privilege: {role} {STATE_SCHEMA}.{table} {bad_columns}")
    for role in (*roles, MIGRATE_ROLE):
        for signature, function in functions.items():
            _require_contract(
                effective.function.get((role, signature)) == (role in (function.caller, function.owner)),
                f"function privilege: {role} {signature}")


@dataclass(frozen=True)
class _EffectiveRights:
    database: dict
    table: dict
    column: dict
    function: dict
    sequences: list
    sequence: dict
    state: dict
    state_column: dict


async def _effective_rights(conn, roles, tables, functions) -> _EffectiveRights:
    """Effective privileges of each managed role, one query per object kind.

    Callers have already checked that every table and function exists, but
    each statement sees a new snapshot, so an object dropped meanwhile is
    absent here. Callers treat an absent result as a mismatch, never a pass.
    """
    roles = list(roles)
    cur = await conn.execute(
        "SELECT r,has_database_privilege(r,current_database(),'CREATE'),"
        "has_schema_privilege(r,'public','CREATE') FROM unnest(%s::text[]) r", (roles,))
    database = {row[0]: tuple(row[1:]) for row in await cur.fetchall()}
    cur = await conn.execute(
        "SELECT r,c.relname,p,has_table_privilege(r,c.oid,p) "
        "FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
        "CROSS JOIN unnest(%s::text[]) r CROSS JOIN unnest(%s::text[]) p "
        "WHERE n.nspname='public' AND c.relname=ANY(%s) AND c.relkind IN ('r','p','v','m','f')",
        (roles, list(PRIVILEGES), list(tables)))
    table = {tuple(row[:3]): row[3] for row in await cur.fetchall()}
    cur = await conn.execute(
        "SELECT r,n.nspname,c.relname,a.attname,p,has_column_privilege(r,c.oid,a.attnum,p) "
        "FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
        "JOIN pg_attribute a ON a.attrelid=c.oid AND a.attnum>0 AND NOT a.attisdropped "
        "CROSS JOIN unnest(%s::text[]) r "
        "CROSS JOIN unnest(ARRAY['SELECT','INSERT','UPDATE','REFERENCES']) WITH ORDINALITY q(p,o) "
        "WHERE ((n.nspname='public' AND c.relname=ANY(%s)) OR n.nspname=%s) AND c.relkind IN ('r','p','v','m','f') "
        "ORDER BY c.relname,a.attnum,q.o", (roles, list(tables), STATE_SCHEMA))
    column, state_column = {}, {}
    for role, schema, name, attribute, privilege, allowed in await cur.fetchall():
        target = state_column if schema == STATE_SCHEMA else column
        target.setdefault((role, name), []).append((attribute, privilege, allowed))
    cur = await conn.execute(
        "SELECT r,f,has_function_privilege(r,to_regprocedure(f),'EXECUTE') "
        "FROM unnest(%s::text[]) r CROSS JOIN unnest(%s::text[]) f "
        "WHERE to_regprocedure(f) IS NOT NULL", ([*roles, MIGRATE_ROLE], list(functions)))
    function = {tuple(row[:2]): row[2] for row in await cur.fetchall()}
    sequences = await _sequences(conn, tables)
    cur = await conn.execute(
        "SELECT r,s.relname,p,has_sequence_privilege(r,s.oid,p) "
        "FROM pg_class s JOIN pg_namespace n ON n.oid=s.relnamespace "
        "CROSS JOIN unnest(%s::text[]) r CROSS JOIN unnest(%s::text[]) p "
        "WHERE n.nspname='public' AND s.relkind='S' AND s.relname=ANY(%s)",
        (roles, list(SEQUENCE_PRIVILEGES), [sequence for _, sequence in sequences]))
    sequence = {tuple(row[:3]): row[3] for row in await cur.fetchall()}
    cur = await conn.execute(
        "SELECT r,c.relname,p,has_table_privilege(r,c.oid,p) "
        "FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
        "CROSS JOIN unnest(%s::text[]) r CROSS JOIN unnest(%s::text[]) p "
        "WHERE n.nspname=%s AND c.relkind IN ('r','p','v','m','f')",
        (roles, list(PRIVILEGES), STATE_SCHEMA))
    state = {tuple(row[:3]): row[3] for row in await cur.fetchall()}
    return _EffectiveRights(database, table, column, function, sequences, sequence, state, state_column)


async def _validate_storage_triggers(conn) -> None:
    expected = {}
    charged_tables = OWNED_TABLES + ("geocode_discovery", "raw_replay_receipts")
    for table in charged_tables:
        for event, kind, old_table, new_table in (
            ("insert", 4, None, "storage_new_rows"),
            ("update", 16, "storage_old_rows", "storage_new_rows"),
            ("delete", 8, "storage_old_rows", None),
        ):
            expected[table, "storage_charge_" + event] = (
                "storage_apply_statement", kind, (), False, False, old_table, new_table)
        expected[table, "storage_write_admission"] = (
            "storage_write_admission", 30, (), False, False, None, None)
        expected[table, "storage_row_account_guard"] = (
            "storage_row_account_guard", 17, (), False, False, None, None)
    expected.update({
        ("device_storage_envelopes", "storage_envelope_metadata"):
            ("storage_envelope_metadata", 13, (), False, False, None, None),
        ("accounts", "storage_account_init"): ("storage_account_init", 5, (), False, False, None, None),
        ("accounts", "storage_avatar_change"):
            ("storage_avatar_change", 17, ("avatar_bytes", "avatar_mime"), False, False, None, None),
        ("device_storage_envelopes", "storage_envelope_final"):
            ("storage_check_envelope", 29, (), True, True, None, None),
        ("accounts", "a_storage_grant_account"):
            ("storage_grant_account", 5, (), False, False, None, None),
        ("account_usage", "storage_capture_quota_baseline"):
            ("storage_capture_quota_baseline", 23, (), False, False, None, None),
        ("account_usage", "storage_ceiling_final"):
            ("storage_check_ceiling", 21, (), True, True, None, None),
        ("trips", "geocode_trip_generation"): ("geocode_trip_generation", 23, (), False, False, None, None),
        ("tracking_devices", "geocode_device_generation"):
            ("geocode_device_generation", 23, (), False, False, None, None),
        ("accounts", "z_geocode_account_init"): ("geocode_account_init", 5, (), False, False, None, None),
        ("geocode_cache", "geocode_intents_delete"):
            ("geocode_endpoint_intents", 8, (), False, False, "geocode_old_rows", None),
    })
    for table in ("trips", "tracking_devices"):
        for event, kind, old_table, new_table in (
            ("insert", 4, None, "geocode_new_rows"),
            ("update", 16, "geocode_old_rows", "geocode_new_rows"),
            ("delete", 8, "geocode_old_rows", None),
        ):
            expected[table, "geocode_intents_" + event] = (
                "geocode_endpoint_intents", kind, (), False, False, old_table, new_table)
    cur = await conn.execute(
        "SELECT c.relname,t.tgname,p.proname,t.tgtype,"
        "ARRAY(SELECT a.attname FROM pg_attribute a WHERE a.attrelid=t.tgrelid "
        "AND a.attnum=ANY(t.tgattr) ORDER BY a.attnum),"
        "t.tgdeferrable,t.tginitdeferred,t.tgenabled,t.tgnargs,t.tgqual IS NULL,"
        "p.pronamespace='public'::regnamespace,t.tgconstraint<>0,t.tgoldtable,t.tgnewtable "
        "FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid "
        "JOIN pg_proc p ON p.oid=t.tgfoid WHERE NOT t.tgisinternal "
        "AND c.relnamespace='public'::regnamespace AND c.relname=ANY(%s)",
        (list(TABLES),))
    rows = await cur.fetchall()
    found = {(row[0], row[1]) for row in rows}
    _require_contract(found == set(expected),
        f"storage trigger set: unexpected {sorted(found - set(expected))} missing {sorted(set(expected) - found)}")
    for (table, name, function, kind, columns, deferred, initially, enabled, args,
         no_qual, public, constraint, old_table, new_table) in rows:
        actual = (function, kind, tuple(columns), deferred, initially, old_table, new_table)
        _require_contract(actual == expected[table, name]
                          and enabled == "O" and args == 0 and no_qual and public
                          and constraint == deferred,
                          f"storage trigger definition: {table}.{name}")


async def _check_storage_grants(conn) -> None:
    """One policy row, a grant for every account, and finite grants funded."""
    cur = await conn.execute(
        "SELECT (SELECT COUNT(*) FROM public.storage_policy)=1 "
        "AND NOT EXISTS(SELECT 1 FROM public.accounts a LEFT JOIN public.storage_grants g "
        "ON g.account_id=a.id WHERE g.account_id IS NULL) "
        "AND (SELECT COALESCE(SUM(g.account_limit_bytes),0) FROM public.storage_grants g) "
        "<= (SELECT p.instance_budget_bytes-p.instance_reserve_bytes "
        "FROM public.storage_policy p WHERE p.id=1)")
    _require_contract(await cur.fetchone() == (True,), "storage grant data")


@contextmanager
def _safe_errors():
    """Role setup handles credentials, so only a cause known to be safe is shown."""
    try:
        yield
    except (_RolesUsedElsewhere, ContractMismatch, RoleStateMissingError, SchemaRefusedError):
        raise
    except Exception:
        raise RoleSetupError("application database setup failed") from None


async def _has_role_state(conn) -> bool:
    cur = await conn.execute("SELECT to_regclass('odograph_service.managed_role_state') IS NOT NULL")
    return (await cur.fetchone())[0]


async def _check_new_install(conn) -> None:
    """Refuse a database that lost its role state, changing nothing.

    A new install has none yet. Neither has one whose first 1.x start stopped
    after its migrations, which may hold an account from before 1.0. The
    migrations enable row-level security, but only the role setup adds the
    policies and hands the tables to a managed role.
    """
    applied = await read_ledger(conn) or ()
    migrated = any(version >= FIRST_2_0_MIGRATION for version in applied)
    cur = await conn.execute(
        "SELECT EXISTS (SELECT 1 FROM pg_policies WHERE schemaname='public') "
        "OR EXISTS (SELECT 1 FROM pg_class WHERE relnamespace='public'::regnamespace "
        "AND relkind IN ('r','p','v','m','f') AND pg_get_userbyid(relowner)=ANY(%s))", (list(ALL_ROLES),))
    if migrated or (await cur.fetchone())[0]:
        # A 1.x start sets up the roles again, but fails if the schema exists.
        cur = await conn.execute("SELECT to_regnamespace('odograph_service') IS NULL")
        raise RoleStateMissingError(not migrated and (await cur.fetchone())[0])


async def _create_role_state(conn) -> None:
    await conn.execute("CREATE SCHEMA odograph_service")
    await conn.execute(
        "CREATE TABLE odograph_service.managed_role_state (id smallint PRIMARY KEY CHECK(id=1),"
        "contract_version text NOT NULL,owner_role text NOT NULL,installation_id uuid NOT NULL,"
        "runtime_password text NOT NULL,control_password text NOT NULL);"
        "CREATE TABLE odograph_service.recovery_metadata (id smallint PRIMARY KEY CHECK(id=1),"
        "contract_version text NOT NULL,owner_role text NOT NULL,installation_id uuid NOT NULL)")
    installation = uuid4()
    await conn.execute("INSERT INTO odograph_service.managed_role_state VALUES(1,%s,%s,%s,%s,%s)",
        (CONTRACT_VERSION, MIGRATE_ROLE, installation, secrets.token_urlsafe(32), secrets.token_urlsafe(32)))
    await conn.execute("INSERT INTO odograph_service.recovery_metadata VALUES(1,%s,%s,%s)",
        (CONTRACT_VERSION, MIGRATE_ROLE, installation))


async def _create_identities(conn) -> ManagedRoleState:
    """Create the roles, or reset them, with the passwords this database holds.

    The caller has checked that no other database uses them."""
    state = await _load_state(conn)
    await _identities(conn)
    # ALTER ROLE locks shared catalog rows. Recheck after any
    # concurrent setup commits, before changing its credentials.
    await _check_role_database_ownership(conn)
    for role, password in ((CONTROL_ROLE, state.control_password), (RUNTIME_ROLE, state.runtime_password)):
        verifier = conn.pgconn.encrypt_password(password.encode(), role.encode(), b"scram-sha-256").decode()
        await conn.execute(sql.SQL("ALTER ROLE {} LOGIN PASSWORD {}").format(sql.Identifier(role), sql.Literal(verifier)))
    return state


async def _check_contract_version(conn) -> None:
    cur = await conn.execute("SELECT security_contract_version FROM public.instance_state WHERE id=1")
    _require_contract(await cur.fetchone() == (CONTRACT_VERSION,), "security contract version")


async def setup_database(conn, config=None, *, restoring: bool = False) -> ManagedRoleState:
    """Migrate, apply the role contract and validate it, in one transaction.

    `conn` is a superuser's connection, and its transaction is the caller's to
    commit. An upgrade first refuses drift. The contract is applied on a new
    install, when a migration ran, and on a restore; any other start changes no
    right and refuses drift. A restore has no rights to check beforehand, since
    the archive was loaded without them.
    """
    migration_paths()  # refuses a misnamed file before anything else
    await lock_migrations(conn)
    await conn.execute("SELECT pg_advisory_xact_lock(%s)", (ROLE_SETUP_ADVISORY_LOCK_KEY,))
    # Before any other check or write: another release may have changed what
    # those expect.
    await check_database_schema(conn)
    with _safe_errors():
        new = not await _has_role_state(conn)
        if new or restoring:
            await _check_role_database_ownership(conn)
        if new and not restoring:
            await _check_new_install(conn)
    pending = await pending_migrations(conn)
    with _safe_errors():
        if restoring:
            _require(not new)
            await _check_contract_version(conn)
            if not pending:
                # The apply step would quietly replace one a damaged archive lacks.
                await _check_contract_functions_exist(conn, FUNCTIONS)
            await _create_identities(conn)
        elif pending and not new:
            await _check_contract_version(conn)
            await _validate_before_migrating(conn, await _load_state(conn), pending)
    await apply_migrations(conn, pending.values(), config)
    with _safe_errors():
        await _check_contract_version(conn)
        if new:
            await _create_role_state(conn)
            await _create_identities(conn)
        if new or pending or restoring:
            # A table cannot be altered while a row change waits for its
            # constraint trigger.
            await conn.execute("SET CONSTRAINTS ALL IMMEDIATE; SET CONSTRAINTS ALL DEFERRED")
            await _apply_contract(conn, pending)
        if restoring:
            await _revoke_restored_security_state(conn)
        state = await _load_state(conn)
        await validate_application_contract(conn, state)
        await _check_storage(conn, config, restoring=restoring)
        return state


async def _check_storage(conn, config, *, restoring: bool = False) -> None:
    """Check the storage accounting, and with `config` set the instance's limits."""
    if restoring:
        await conn.execute("SELECT public.reconcile_storage_usage()")
    cur = await conn.execute("SELECT public.storage_usage_consistent()")
    _require_contract(await cur.fetchone() == (True,), "storage accounting data")
    await _check_storage_grants(conn)
    cur = await conn.execute(
        "SELECT NOT EXISTS(SELECT 1 FROM public.accounts a JOIN public.storage_grants g "
        "ON g.account_id=a.id WHERE a.is_admin AND g.limit_mode<>'unlimited')")
    _require_contract(await cur.fetchone() == (True,), "administrator storage grant")
    if config is not None:
        await conn.execute(
            "SELECT public.storage_configure_limits(%s,%s,%s,%s,%s)",
            (config.storage_account_limit_bytes,
             config.storage_raw_limit_bytes,
             config.storage_enhancement_limit_bytes,
             config.storage_instance_budget_bytes,
             config.storage_instance_reserve_bytes),
        )
        # After any configured change, so a new default never refuses startup.
        await _check_storage_grants(conn)
    cur = await conn.execute(
        "SELECT NOT EXISTS(SELECT 1 FROM public.storage_grants g "
        "CROSS JOIN public.storage_policy p WHERE p.id=1 AND g.limit_mode='default' "
        "AND (g.account_limit_bytes IS DISTINCT FROM p.account_default_bytes "
        "OR g.raw_limit_bytes IS DISTINCT FROM p.raw_default_bytes "
        "OR g.enhancement_limit_bytes IS DISTINCT FROM p.enhancement_default_bytes))")
    _require_contract(await cur.fetchone() == (True,), "default storage grant policy")
    # Custom sub-limits follow the policy, clamped to the custom limit.
    cur = await conn.execute(
        "SELECT NOT EXISTS(SELECT 1 FROM public.storage_grants g "
        "CROSS JOIN public.storage_policy p WHERE p.id=1 AND g.limit_mode='custom' "
        "AND (g.raw_limit_bytes IS DISTINCT FROM CASE WHEN p.raw_default_bytes IS NULL "
        "THEN NULL ELSE LEAST(p.raw_default_bytes,g.account_limit_bytes) END "
        "OR g.enhancement_limit_bytes IS DISTINCT FROM CASE WHEN p.enhancement_default_bytes "
        "IS NULL THEN NULL ELSE LEAST(p.enhancement_default_bytes,g.account_limit_bytes) END))")
    _require_contract(await cur.fetchone() == (True,), "custom storage grant policy")


async def prepare_application_roles(database_url: str, *, restoring: bool = False,
                                    storage_config=None) -> ManagedRoleState:
    """`setup_database` on a connection of its own."""
    async with await _SafeConnection.connect(database_url) as conn:
        return await setup_database(conn, storage_config, restoring=restoring)


async def validated_role_state(database_url: str) -> ManagedRoleState:
    """Check a database for a command, which never migrates or sets up roles."""
    with _safe_errors():
        async with await _SafeConnection.connect(database_url) as conn:
            await conn.execute("SELECT pg_advisory_xact_lock(%s)", (ROLE_SETUP_ADVISORY_LOCK_KEY,))
            await check_database_schema(conn)
            missing = await unapplied_migrations(conn)
            if missing:
                raise SchemaPendingError(min(missing))
            await _check_contract_version(conn)
            _require_contract(await _has_role_state(conn), "managed role state is missing")
            state = await _load_state(conn)
            await validate_application_contract(conn, state)
            await _check_storage(conn, None)
            return state


@asynccontextmanager
async def application_role_pools(database_url: str):
    """Restricted pools for an operator command, on a database it can use as it is."""
    state = await validated_role_state(database_url)
    async with open_role_pools(database_url, state) as pools:
        yield pools


# SQLSTATEs that say the catalogs are not as the contract has them: a right, a
# schema or an object that the check itself needs is gone.
_MISSING_ACCESS = (errors.InsufficientPrivilege, errors.UndefinedTable, errors.UndefinedColumn,
                   errors.UndefinedFunction, errors.InvalidSchemaName)


async def validate_restricted_connection(conn, state: ManagedRoleState, role: str) -> None:
    """The full validation, as one of the restricted roles sees the database."""
    try:
        async with conn.transaction():
            cur = await conn.execute("SELECT session_user,current_user,current_database(),NULLIF(current_setting('app.account_id',true),'')")
            _require_contract(await cur.fetchone() == (role, role, state.database_name, None), "connection identity")
            await check_runtime_privileges(conn)
            await validate_application_contract(conn, state)
    except _MISSING_ACCESS as exc:
        raise ContractMismatch(
            f"application database security contract mismatch: {role} cannot read the catalog ({exc.sqlstate})") from None


@asynccontextmanager
async def open_role_pools(database_url: str, state: ManagedRoleState):
    """Validate the contract once as each restricted role, then pool its
    connections. A later connection checks only its own privileges."""
    pools = []

    async def configure(conn):
        # The transaction commits the setting, leaving the connection idle.
        async with conn.transaction():
            await disable_session_jit(conn)
            await check_runtime_privileges(conn)

    try:
        for role in (CONTROL_ROLE, RUNTIME_ROLE):
            conninfo = role_conninfo(database_url, state, role)
            async with await _SafeConnection.connect(conninfo) as conn:
                await validate_restricted_connection(conn, state, role)
            max_size = CONTROL_POOL_MAX_SIZE if role == CONTROL_ROLE else RUNTIME_POOL_MAX_SIZE
            # The check replaces a connection the server closed while it was idle.
            pool = AsyncConnectionPool(conninfo, connection_class=_SafeConnection, min_size=1,
                max_size=max_size, open=False, configure=configure,
                check=AsyncConnectionPool.check_connection, timeout=5, name=f"application-{role}")
            pools.append(pool)
            await pool.open(wait=True, timeout=5)
        yield RolePools(control=pools[0], runtime=pools[1])
    finally:
        for pool in reversed(pools):
            await pool.close()


async def prepare_application_restore(database_url: str) -> None:
    """Create quarantined identities before restoring role-bearing objects."""
    try:
        async with await _SafeConnection.connect(database_url) as conn:
            await conn.execute("SELECT pg_advisory_xact_lock(%s)", (ROLE_SETUP_ADVISORY_LOCK_KEY,))
            await _check_role_database_ownership(conn)
            await _identities(conn, quarantine=True)
            await _check_role_database_ownership(conn)
    except _RolesUsedElsewhere:
        raise
    except Exception:
        raise RoleSetupError("application restore identity setup failed") from None


async def finalize_application_restore(database_url: str) -> None:
    await prepare_application_roles(database_url, restoring=True)
    async with application_role_pools(database_url):
        pass


def main():
    import argparse
    import asyncio
    import os
    parser = argparse.ArgumentParser(description="Verify or recover the application database role contract")
    parser.add_argument("command", choices=("prepare-restore", "finalize-restore", "verify"))
    args = parser.parse_args()
    async def run():
        database_url = os.environ.get("DATABASE_URL")
        if not database_url:
            raise RoleSetupError("DATABASE_URL is required")
        if args.command == "prepare-restore":
            await prepare_application_restore(database_url)
        elif args.command == "finalize-restore":
            await finalize_application_restore(database_url)
        else:
            async with application_role_pools(database_url):
                pass
    try:
        asyncio.run(run())
    except (RoleSetupError, SchemaRefusedError) as exc:
        parser.exit(1, str(exc) + "\n")


if __name__ == "__main__":
    main()
