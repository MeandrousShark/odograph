"""Managed identities and the activated ownership security contract.

The isolated P0 fixture keeps its own validator. This module validates the
live schema exactly: every account-owned table has its account policies with
row-level security enabled and forced, while control and reference tables
have no row-level security.
"""
from __future__ import annotations

import secrets
import re
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from uuid import uuid4

from psycopg import sql
from psycopg_pool import AsyncConnectionPool

from app.account_context import CONTROL_ROLE, MIGRATE_ROLE, RUNTIME_ROLE, check_runtime_privileges
from app.db import ROLE_SETUP_ADVISORY_LOCK_KEY, SchemaRefusedError, check_database_schema
from app.role_setup import (
    ALL_ROLES, BOOTSTRAP_ROLE, ManagedRoleState, RolePools, RoleSetupError,
    _SafeConnection, _identities, disable_session_jit, _policy_expression, role_conninfo,
)

CONTRACT_VERSION = "ownership-activated-v1"
STATE_SCHEMA = "odograph_service"
CONTROL_POOL_MAX_SIZE = 5
RUNTIME_POOL_MAX_SIZE = 6
OWNED_TABLES = (
    "raw_messages", "points", "stays", "trips", "detector_state", "places",
    "tag_rules", "geocode_cache", "trip_boundary_overrides", "vehicles",
    "mileage_rates", "odometer_readings", "expenses", "nudge_delivery_windows",
    "odometer_reminder_windows", "email_deliveries", "account_settings",
    "tracking_devices", "tracking_device_aliases", "ingest_credentials", "geocode_retry",
    "trip_warning_acks",
)
STORAGE_TABLES = ("account_usage", "device_storage_envelopes")
S2_PROTECTED_TABLES = ("storage_grants", "storage_quota_baseline", "raw_replay_receipts")
S2_TABLES = S2_PROTECTED_TABLES + ("storage_policy",)
GEOCODE_TABLES = ("geocode_retry", "geocode_discovery")
GEOCODE_PROTECTED_TABLES = ("geocode_discovery",)
WARNING_ACK_TABLES = ("trip_warning_acks",)
# Authentication metadata: protected, uncharged and without admission triggers.
API_GRANT_TABLES = ("api_grants",)
# Pending requests have no account until approval (control state, like
# oidc_attempts); codes are account-bound. Both are reached only through
# their functions.
MOBILE_AUTHORIZATION_PROTECTED_TABLES = ("mobile_authorization_codes",)
MOBILE_AUTHORIZATION_CONTROL_TABLES = ("mobile_authorization_requests",)
MOBILE_AUTHORIZATION_TABLES = MOBILE_AUTHORIZATION_PROTECTED_TABLES + MOBILE_AUTHORIZATION_CONTROL_TABLES
PROTECTED_TABLES = (("email_challenges",) + STORAGE_TABLES + GEOCODE_PROTECTED_TABLES + S2_PROTECTED_TABLES
                    + API_GRANT_TABLES + MOBILE_AUTHORIZATION_PROTECTED_TABLES)
CONTROL_TABLES = (
    "accounts", "oidc_identities", "instance_state", "invitations",
    "oidc_attempts", "oidc_action_proofs", "account_security_audit", "storage_policy",
) + MOBILE_AUTHORIZATION_CONTROL_TABLES
REFERENCE_TABLES = ("schema_migrations", "reference_mileage_rates")
TABLES = OWNED_TABLES + PROTECTED_TABLES + CONTROL_TABLES + REFERENCE_TABLES
CREDENTIAL_COLUMNS = (
    "public_id", "basic_username", "account_id", "tracking_device_id", "kind",
    "generation", "revoked_at", "created_at", "updated_at",
)
COLUMN_SELECT = {
    (RUNTIME_ROLE, "ingest_credentials"): CREDENTIAL_COLUMNS,
    (CONTROL_ROLE, "ingest_credentials"): (
        "public_id", "basic_username", "secret_hash", "account_id", "tracking_device_id",
        "kind", "generation", "revoked_at",
    ),
    (CONTROL_ROLE, "tracking_devices"): ("id", "account_id", "enabled", "generation", "revoked_at"),
}
ACCOUNT_CONTROL_UPDATE_COLUMNS = (
    "updated_at", "avatar_bytes", "avatar_mime", "avatar_updated_at", "display_name",
)
BOOTSTRAP_INSERT_TABLES = ("accounts", "account_settings", "vehicles", "tag_rules", "mileage_rates")
BOOTSTRAP_LOCK_TABLES = ("accounts", "ingest_credentials", "tracking_devices", "tracking_device_aliases")
SQL_DIR = Path(__file__).resolve().parents[1] / "scripts" / "sql"
MIGRATIONS_DIR = Path(__file__).resolve().parents[1] / "migrations"
FUNCTION_FILES = (
    "account_bootstrap.sql", "account_admission.sql", "tracking_admission.sql",
    "member_invitations.sql",
    "oidc_attempts.sql",
    "oidc_methods.sql",
    "account_lifecycle.sql",
)
@dataclass(frozen=True)
class FunctionSpec:
    signature: str
    caller: str
    source: str
    owner: str = BOOTSTRAP_ROLE
    security_definer: bool = True
    language: str = "plpgsql"
    volatility: str = "v"


FUNCTION_SPECS = (
    FunctionSpec("public.bootstrap_first_account(text,text,text)", CONTROL_ROLE, "account_bootstrap.sql"),
    FunctionSpec("public.assert_account_active(bigint,bigint)", RUNTIME_ROLE, "account_admission.sql"),
    FunctionSpec("public.assert_import_account_exclusive(bigint,bigint)", RUNTIME_ROLE,
                 "039_import_account_admission.sql", MIGRATE_ROLE),
    FunctionSpec("public.assert_tracking_credential(text,bigint,bigint,bigint,text)", RUNTIME_ROLE, "tracking_admission.sql"),
    FunctionSpec("public.issue_member_invitation(bigint,bigint,text,text)", CONTROL_ROLE, "member_invitations.sql"),
    FunctionSpec("public.resend_member_invitation(bigint,bigint,bigint,text)", CONTROL_ROLE, "member_invitations.sql"),
    FunctionSpec("public.revoke_member_invitation(bigint,bigint,bigint)", CONTROL_ROLE, "member_invitations.sql"),
    FunctionSpec("public.list_member_invitations(bigint,bigint)", CONTROL_ROLE, "member_invitations.sql"),
    FunctionSpec("public.admit_member_invitation_send(bigint,bigint,bigint)", CONTROL_ROLE, "member_invitations.sql"),
    FunctionSpec("public.redeem_member_invitation(text,text,text)", CONTROL_ROLE, "member_invitations.sql"),
    FunctionSpec("public.redeem_oidc_member_invitation(text,text,text,text,text,text)", CONTROL_ROLE, "member_invitations.sql"),
    FunctionSpec("public.start_oidc_attempt(text,text,text,text,bigint,bigint,text,text,text)", CONTROL_ROLE, "oidc_attempts.sql"),
    FunctionSpec("public.consume_oidc_attempt(text,text,text,text,bigint,bigint)", CONTROL_ROLE, "oidc_attempts.sql"),
    FunctionSpec("public.finish_oidc_reauth(text,text,text,bigint,bigint,text,text,timestamptz)", CONTROL_ROLE, "oidc_attempts.sql"),
    FunctionSpec("public.consume_oidc_action_proof(bigint,bigint,text,text,text)", CONTROL_ROLE, "oidc_attempts.sql"),
    FunctionSpec("public.link_oidc_identity(bigint,bigint,text,text,text,text)", CONTROL_ROLE, "oidc_methods.sql"),
    FunctionSpec("public.unlink_oidc_identity(bigint,bigint,text,text)", CONTROL_ROLE, "oidc_methods.sql"),
    FunctionSpec("public.replace_account_password(bigint,bigint,text)", CONTROL_ROLE, "oidc_methods.sql"),
    FunctionSpec("public.sign_out_account_everywhere(bigint,bigint)", CONTROL_ROLE, "oidc_methods.sql"),
    FunctionSpec("public.issue_email_challenge(bigint,bigint,text,text,text)", CONTROL_ROLE, "031_password_reset.sql"),
    FunctionSpec("public.revoke_email_challenge(bigint,text,text)", CONTROL_ROLE, "030_email_challenges.sql"),
    FunctionSpec("public.consume_email_challenge(bigint,bigint,text,text)", CONTROL_ROLE, "030_email_challenges.sql"),
    FunctionSpec("public.email_challenge_send_usable(bigint,bigint,text,text)", CONTROL_ROLE, "035_admin_recovery.sql"),
    FunctionSpec("public.issue_password_reset(bigint,text,text,text)", CONTROL_ROLE, "035_admin_recovery.sql"),
    FunctionSpec("public.issue_admin_password_reset(bigint,bigint,bigint,text)", CONTROL_ROLE, "035_admin_recovery.sql"),
    FunctionSpec("public.revoke_password_reset(text)", CONTROL_ROLE, "031_password_reset.sql"),
    FunctionSpec("public.password_reset_usable(text,boolean)", CONTROL_ROLE, "031_password_reset.sql"),
    FunctionSpec("public.password_reset_send_usable(text,bigint,bigint)", CONTROL_ROLE, "035_admin_recovery.sql"),
    FunctionSpec("public.consume_password_reset(text,text)", CONTROL_ROLE, "031_password_reset.sql"),
    FunctionSpec("public.host_reset_password(bigint,text)", CONTROL_ROLE, "031_password_reset.sql"),
    FunctionSpec("public.admin_set_account_enabled(bigint,bigint,bigint,boolean)", CONTROL_ROLE, "account_lifecycle.sql"),
    FunctionSpec("public.list_account_security_audit(bigint,bigint)", CONTROL_ROLE, "account_lifecycle.sql"),
    FunctionSpec("public.prune_account_security_audit()", CONTROL_ROLE, "account_lifecycle.sql"),
    FunctionSpec("public.admin_request_account_deletion(bigint,bigint,bigint,text,boolean)", CONTROL_ROLE, "account_lifecycle.sql"),
    FunctionSpec("public.admin_cancel_account_deletion(bigint,bigint,bigint)", CONTROL_ROLE, "account_lifecycle.sql"),
    FunctionSpec("public.admin_purge_account(bigint,bigint,bigint,text,boolean,text,text)", CONTROL_ROLE, "account_lifecycle.sql"),
)
# Compatibility views for older-schema upgrade fixtures and focused tests.
INVITATION_FUNCTIONS = tuple(s.signature for s in FUNCTION_SPECS if s.source == "member_invitations.sql")
OIDC_ATTEMPT_FUNCTIONS = tuple(s.signature for s in FUNCTION_SPECS if s.source == "oidc_attempts.sql")
OIDC_METHOD_FUNCTIONS = tuple(s.signature for s in FUNCTION_SPECS if s.source == "oidc_methods.sql")
ACCOUNT_LIFECYCLE_FUNCTIONS = tuple(s.signature for s in FUNCTION_SPECS if s.source == "account_lifecycle.sql")
IMPORT_ADMISSION_FUNCTIONS = tuple(s.signature for s in FUNCTION_SPECS
                                   if s.source == "039_import_account_admission.sql")
EMAIL_CHALLENGE_FUNCTIONS = tuple(s.signature for s in FUNCTION_SPECS if "email_challenge" in s.signature)
PASSWORD_RESET_FUNCTIONS = tuple(s.signature for s in FUNCTION_SPECS
                                 if s.source in ("031_password_reset.sql", "035_admin_recovery.sql")
                                 and s.signature not in EMAIL_CHALLENGE_FUNCTIONS)
STORAGE_FUNCTIONS = tuple(
    "public.storage_charge_" + table + "(public." + table + ")" for table in OWNED_TABLES if table not in GEOCODE_TABLES + WARNING_ACK_TABLES
) + (
    "public.storage_account_init()", "public.storage_apply_statement()",
    "public.storage_row_account_guard()",
    "public.storage_avatar_change()", "public.storage_check_envelope()",
    "public.storage_write_admission()", "public.storage_envelope_metadata()",
    "public.storage_expected_usage()", "public.storage_expected_envelopes()",
    "public.storage_usage_consistent()", "public.reconcile_storage_usage()",
)
FUNCTION_SPECS += tuple(
    FunctionSpec(signature, MIGRATE_ROLE, "040_storage_accounting.sql", MIGRATE_ROLE,
                 not signature.startswith("public.storage_charge_"),
                 "sql" if signature.startswith(("public.storage_charge_", "public.storage_expected_",
                                                "public.storage_usage_consistent")) else "plpgsql",
                 "i" if signature.startswith("public.storage_charge_") else
                 "s" if signature.startswith(("public.storage_expected_", "public.storage_usage_consistent")) else "v")
    for signature in STORAGE_FUNCTIONS
)
GEOCODE_FUNCTION_SPECS = tuple(
    FunctionSpec("public.storage_charge_" + table + "(public." + table + ")",
                 MIGRATE_ROLE, "041_geocode_progress.sql", MIGRATE_ROLE, False, "sql", "i")
    for table in GEOCODE_TABLES
) + tuple(
    FunctionSpec(signature, caller, "041_geocode_progress.sql", MIGRATE_ROLE)
    for signature, caller in (
        ("public.geocode_trip_generation()", MIGRATE_ROLE),
        ("public.geocode_device_generation()", MIGRATE_ROLE),
        ("public.geocode_endpoint_intents()", MIGRATE_ROLE),
        ("public.geocode_account_init()", MIGRATE_ROLE),
        ("public.geocode_record_coordinate_turn(bigint)", RUNTIME_ROLE),
        ("public.geocode_discover_page(bigint)", RUNTIME_ROLE),
        ("public.geocode_representative_source(bigint,numeric,numeric)", RUNTIME_ROLE),
    )
)
GEOCODE_FUNCTIONS = tuple(spec.signature for spec in GEOCODE_FUNCTION_SPECS)
FUNCTION_SPECS = tuple(
    replace(spec, source="041_geocode_progress.sql")
    if spec.signature == "public.storage_expected_usage()" else spec
    for spec in FUNCTION_SPECS
) + GEOCODE_FUNCTION_SPECS
STORAGE_FUNCTIONS += tuple(spec.signature for spec in GEOCODE_FUNCTION_SPECS
                           if spec.signature.startswith("public.storage_charge_"))
S2_FUNCTION_SPECS = (
    FunctionSpec("public.storage_charge_raw_replay_receipts(public.raw_replay_receipts)",
                 MIGRATE_ROLE, "042_storage_ceiling.sql", MIGRATE_ROLE, False, "sql", "i"),
    FunctionSpec("public.storage_grant_account()", MIGRATE_ROLE,
                 "042_storage_ceiling.sql", MIGRATE_ROLE),
    FunctionSpec("public.storage_capture_quota_baseline()", MIGRATE_ROLE,
                 "042_storage_ceiling.sql", MIGRATE_ROLE),
    FunctionSpec("public.storage_check_ceiling()", MIGRATE_ROLE,
                 "042_storage_ceiling.sql", MIGRATE_ROLE),
    FunctionSpec("public.storage_find_replay(bigint,text,text,bytea,text)", RUNTIME_ROLE,
                 "042_storage_ceiling.sql", MIGRATE_ROLE),
    FunctionSpec("public.storage_record_replay(bigint,bigint,text,text)", RUNTIME_ROLE,
                 "042_storage_ceiling.sql", MIGRATE_ROLE),
    FunctionSpec("public.storage_configure_limits(bigint,bigint,bigint,bigint,bigint)", MIGRATE_ROLE,
                 "042_storage_ceiling.sql", MIGRATE_ROLE),
    FunctionSpec("public.storage_instance_status()", CONTROL_ROLE,
                 "042_storage_ceiling.sql", MIGRATE_ROLE, True, "sql", "s"),
    FunctionSpec("public.storage_geocode_room(bigint,bigint)", MIGRATE_ROLE,
                 "042_storage_ceiling.sql", MIGRATE_ROLE),
    FunctionSpec("public.geocode_refresh_capacity_pause(bigint)", RUNTIME_ROLE,
                 "042_storage_ceiling.sql", MIGRATE_ROLE),
    FunctionSpec("public.geocode_record_capacity_pause(bigint)", RUNTIME_ROLE,
                 "042_storage_ceiling.sql", MIGRATE_ROLE),
)
S2_FUNCTIONS = tuple(spec.signature for spec in S2_FUNCTION_SPECS)
FUNCTION_SPECS = tuple(
    replace(spec, source="042_storage_ceiling.sql")
    if spec.signature in ("public.storage_expected_usage()",
                          "public.reconcile_storage_usage()",
                          "public.geocode_endpoint_intents()",
                          "public.geocode_record_coordinate_turn(bigint)",
                          "public.geocode_discover_page(bigint)") else spec
    for spec in FUNCTION_SPECS
) + S2_FUNCTION_SPECS
STORAGE_FUNCTIONS += ("public.storage_charge_raw_replay_receipts(public.raw_replay_receipts)",)
WARNING_ACK_FUNCTION_SPECS = tuple(
    FunctionSpec("public.storage_charge_" + table + "(public." + table + ")",
                 MIGRATE_ROLE, "044_trip_warning_acks.sql", MIGRATE_ROLE, False, "sql", "i")
    for table in WARNING_ACK_TABLES
)
WARNING_ACK_FUNCTIONS = tuple(spec.signature for spec in WARNING_ACK_FUNCTION_SPECS)
FUNCTION_SPECS = tuple(
    replace(spec, source="044_trip_warning_acks.sql")
    if spec.signature == "public.storage_expected_usage()" else spec
    for spec in FUNCTION_SPECS
) + WARNING_ACK_FUNCTION_SPECS
STORAGE_FUNCTIONS += WARNING_ACK_FUNCTIONS
LIMIT_MODE_FUNCTIONS = (
    "public.storage_grant_account()", "public.storage_check_ceiling()",
    "public.storage_configure_limits(bigint,bigint,bigint,bigint,bigint)",
    "public.storage_instance_status()", "public.storage_geocode_room(bigint,bigint)",
    "public.geocode_refresh_capacity_pause(bigint)",
)
FUNCTION_SPECS = tuple(
    replace(spec, source="046_storage_limit_modes.sql")
    if spec.signature in LIMIT_MODE_FUNCTIONS else spec
    for spec in FUNCTION_SPECS
)
LIMIT_EDITOR_FUNCTION_SPECS = (
    FunctionSpec("public.storage_set_account_grant(bigint,bigint,bigint,text,bigint)", CONTROL_ROLE,
                 "047_storage_limit_editor.sql", MIGRATE_ROLE),
    FunctionSpec("public.storage_list_account_grants(bigint,bigint)", CONTROL_ROLE,
                 "047_storage_limit_editor.sql", MIGRATE_ROLE),
)
LIMIT_EDITOR_FUNCTIONS = tuple(spec.signature for spec in LIMIT_EDITOR_FUNCTION_SPECS)
# Migration 047 also replaces storage_configure_limits so custom grants follow
# the policy sub-limits.
LIMIT_EDITOR_REPLACED_FUNCTIONS = ("public.storage_configure_limits(bigint,bigint,bigint,bigint,bigint)",)
FUNCTION_SPECS = tuple(
    replace(spec, source="047_storage_limit_editor.sql")
    if spec.signature in LIMIT_EDITOR_REPLACED_FUNCTIONS else spec
    for spec in FUNCTION_SPECS
) + LIMIT_EDITOR_FUNCTION_SPECS
API_GRANT_FUNCTION_SPECS = tuple(
    FunctionSpec(signature, CONTROL_ROLE, "048_api_grants.sql", MIGRATE_ROLE)
    for signature in (
        "public.api_grant_create(bigint,bigint,text,text,text,text,text)",
        "public.api_grant_refresh(text,text,text)",
        "public.api_grant_authenticate(text)",
        "public.api_grant_revoke(bigint,text)",
    )
)
API_GRANT_FUNCTIONS = tuple(spec.signature for spec in API_GRANT_FUNCTION_SPECS)
FUNCTION_SPECS += API_GRANT_FUNCTION_SPECS
MOBILE_AUTHORIZATION_FUNCTION_SPECS = tuple(
    FunctionSpec(signature, CONTROL_ROLE, "049_mobile_authorization.sql", MIGRATE_ROLE)
    for signature in (
        "public.mobile_authorization_start(text,text,text,text,text,text,text,text)",
        "public.mobile_authorization_live(text)",
        "public.mobile_authorization_review(text,bigint,bigint)",
        "public.mobile_authorization_approve(text,bigint,bigint,text)",
        "public.mobile_authorization_deny(text,bigint,bigint)",
        "public.mobile_authorization_code_consume(text)",
    )
)
MOBILE_AUTHORIZATION_FUNCTIONS = tuple(spec.signature for spec in MOBILE_AUTHORIZATION_FUNCTION_SPECS)
FUNCTION_SPECS += MOBILE_AUTHORIZATION_FUNCTION_SPECS
API_GRANT_LIST_FUNCTION_SPECS = (
    FunctionSpec("public.api_grant_list(bigint)", CONTROL_ROLE, "050_api_grant_list.sql", MIGRATE_ROLE,
                 True, "sql", "s"),
)
API_GRANT_LIST_FUNCTIONS = tuple(spec.signature for spec in API_GRANT_LIST_FUNCTION_SPECS)
FUNCTION_SPECS += API_GRANT_LIST_FUNCTION_SPECS
FUNCTIONS = {spec.signature: spec.caller for spec in FUNCTION_SPECS}
FUNCTION_OWNERS = {spec.signature: spec.owner for spec in FUNCTION_SPECS}
# Superseded by migration 034 but never dropped. A --no-privileges restore
# recreates it with PostgreSQL's default PUBLIC EXECUTE.
LEGACY_ISSUE_FUNCTION = "public.issue_member_invitation(bigint,text,text)"
# A restore adds the minimum plus a random part below the spread.
RESTORE_AUTH_VERSION_STEP = 1_000_000_000
RESTORE_AUTH_VERSION_SPREAD = 2**48
PRIVILEGES = ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER")
SEQUENCE_PRIVILEGES = ("USAGE", "SELECT", "UPDATE")
STATE_TABLES = ("managed_role_state", "recovery_metadata")


def _contract_function_specs(schema_version: int) -> tuple[FunctionSpec, ...]:
    specs = []
    for spec in FUNCTION_SPECS:
        if schema_version < 50 and spec.signature in API_GRANT_LIST_FUNCTIONS:
            continue
        if schema_version < 49 and spec.signature in MOBILE_AUTHORIZATION_FUNCTIONS:
            continue
        if schema_version < 48 and spec.signature in API_GRANT_FUNCTIONS:
            continue
        if schema_version < 47 and spec.signature in LIMIT_EDITOR_FUNCTIONS:
            continue
        if schema_version < 44 and spec.signature in WARNING_ACK_FUNCTIONS:
            continue
        if schema_version < 42 and spec.signature in S2_FUNCTIONS:
            continue
        if schema_version < 41 and spec.signature in GEOCODE_FUNCTIONS:
            continue
        if schema_version < 44 and spec.signature == "public.storage_expected_usage()":
            source = ("042_storage_ceiling.sql" if schema_version >= 42
                      else "041_geocode_progress.sql" if schema_version >= 41
                      else "040_storage_accounting.sql")
            spec = replace(spec, source=source)
        if schema_version < 47 and spec.signature in LIMIT_EDITOR_REPLACED_FUNCTIONS:
            spec = replace(spec, source="046_storage_limit_modes.sql")
        if schema_version < 46 and spec.signature in LIMIT_MODE_FUNCTIONS:
            spec = replace(spec, source="042_storage_ceiling.sql")
        if schema_version < 42 and spec.signature == "public.reconcile_storage_usage()":
            spec = replace(spec, source="040_storage_accounting.sql")
        if schema_version == 41 and spec.signature in (
            "public.geocode_endpoint_intents()",
            "public.geocode_record_coordinate_turn(bigint)",
            "public.geocode_discover_page(bigint)",
        ):
            spec = replace(spec, source="041_geocode_progress.sql")
        specs.append(spec)
    return tuple(specs)


def _require(ok: bool) -> None:
    if not ok:
        raise RoleSetupError("application database security contract mismatch")


class _RolesUsedElsewhere(RoleSetupError):
    pass


class _ContractMismatch(RoleSetupError):
    """A named security-contract drift. The message is always safe to log."""


def _require_contract(ok: bool, cause: str) -> None:
    if not ok:
        raise _ContractMismatch(f"application database security contract mismatch: {cause}")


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


def _table_rights(role: str, table: str) -> set[str]:
    if role == RUNTIME_ROLE:
        if table in STORAGE_TABLES + GEOCODE_PROTECTED_TABLES + ("storage_grants",):
            return {"SELECT"}
        if table in OWNED_TABLES:
            return {"INSERT", "UPDATE", "DELETE"} | ({"SELECT"} if table != "ingest_credentials" else set())
        if table in REFERENCE_TABLES:
            return {"SELECT"}
    if role == CONTROL_ROLE:
        if table == "accounts":
            return {"SELECT"}
        if table == "oidc_identities":
            return {"SELECT", "INSERT", "UPDATE", "DELETE"}
        if table in ("instance_state", "schema_migrations"):
            return {"SELECT"}
    if role == BOOTSTRAP_ROLE:
        rights = {"SELECT", "DELETE"} if table in OWNED_TABLES + STORAGE_TABLES + GEOCODE_PROTECTED_TABLES + ("accounts", "invitations", "email_challenges") else set()
        if table == "account_security_audit":
            return {"SELECT", "INSERT", "DELETE"}
        if table == "invitations":
            return {"SELECT", "INSERT", "UPDATE", "DELETE"}
        if table in ("oidc_attempts", "oidc_action_proofs"):
            return {"SELECT", "INSERT", "UPDATE", "DELETE"}
        if table == "oidc_identities":
            return {"SELECT", "INSERT", "DELETE"}
        if table == "email_challenges":
            return {"SELECT", "INSERT", "UPDATE", "DELETE"}
        if table in BOOTSTRAP_INSERT_TABLES:
            rights.add("INSERT")
        if table in BOOTSTRAP_LOCK_TABLES or table == "instance_state":
            rights.update(("SELECT", "UPDATE"))
        if table == "reference_mileage_rates":
            rights.add("SELECT")
        return rights
    return set()


def _account_control_update_columns(schema_version: int) -> tuple[str, ...]:
    return tuple(column for column in ACCOUNT_CONTROL_UPDATE_COLUMNS
                 if schema_version >= 43 or column != "display_name")


def _policy_contract(schema_version: int = 50) -> dict[tuple[str, str], tuple[str, str, str | None, str | None]]:
    expression = "account_id = NULLIF(current_setting('app.account_id'::text,true),''::text)::bigint"
    policies = {(table, "account_isolation"): (RUNTIME_ROLE, "ALL", expression, expression)
                for table in OWNED_TABLES + PROTECTED_TABLES
                if table not in ("storage_quota_baseline", "raw_replay_receipts")}
    for table in STORAGE_TABLES + GEOCODE_PROTECTED_TABLES + ("storage_grants",):
        if table in PROTECTED_TABLES:
            policies[table, "account_isolation"] = (RUNTIME_ROLE, "SELECT", expression, None)
    if "public.storage_usage_consistent()" in FUNCTIONS:
        for table in OWNED_TABLES + PROTECTED_TABLES:
            policies[table, "migration_writer"] = (MIGRATE_ROLE, "ALL", "true", "true")
    for table in ("ingest_credentials", "tracking_devices"):
        policies[table, "control_lookup"] = (CONTROL_ROLE, "SELECT", "true", None)
    for table in OWNED_TABLES + PROTECTED_TABLES:
        if _table_rights(BOOTSTRAP_ROLE, table):
            policies[table, "bootstrap_defaults"] = (BOOTSTRAP_ROLE, "ALL", "true", "true")
    if schema_version < 49:
        policies = {key: value for key, value in policies.items() if key[0] not in MOBILE_AUTHORIZATION_TABLES}
    if schema_version < 48:
        policies = {key: value for key, value in policies.items() if key[0] not in API_GRANT_TABLES}
    if schema_version < 44:
        policies = {key: value for key, value in policies.items() if key[0] not in WARNING_ACK_TABLES}
    if schema_version < 42:
        policies = {key: value for key, value in policies.items() if key[0] not in S2_TABLES}
    if schema_version < 41:
        policies = {key: value for key, value in policies.items() if key[0] not in GEOCODE_TABLES}
    return policies


async def _installed_schema_version(conn) -> int:
    cur = await conn.execute("SELECT COALESCE(MAX(version),0) FROM public.schema_migrations")
    return (await cur.fetchone())[0]


async def _sequences(conn):
    cur = await conn.execute(
        "SELECT t.relname,s.relname FROM pg_class s JOIN pg_depend d ON d.objid=s.oid "
        "JOIN pg_class t ON t.oid=d.refobjid JOIN pg_namespace n ON n.oid=t.relnamespace "
        "WHERE s.relkind='S' AND n.nspname='public' AND t.relname=ANY(%s) "
        "AND d.deptype IN ('a','i')", (list(TABLES),))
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


async def _provision(conn) -> None:
    """Initial provisioning or explicit restore only, never a startup repair."""
    schema_version = await _installed_schema_version(conn)
    contract_tables = tuple(table for table in TABLES
                            if (schema_version >= 49 or table not in MOBILE_AUTHORIZATION_TABLES)
                            and (schema_version >= 48 or table not in API_GRANT_TABLES)
                            and (schema_version >= 44 or table not in WARNING_ACK_TABLES)
                            and (schema_version >= 42 or table not in S2_TABLES)
                            and (schema_version >= 41 or table not in GEOCODE_TABLES))
    contract_functions = {signature: caller for signature, caller in FUNCTIONS.items()
                          if (schema_version >= 50 or signature not in API_GRANT_LIST_FUNCTIONS)
                          and (schema_version >= 49 or signature not in MOBILE_AUTHORIZATION_FUNCTIONS)
                          and (schema_version >= 48 or signature not in API_GRANT_FUNCTIONS)
                          and (schema_version >= 47 or signature not in LIMIT_EDITOR_FUNCTIONS)
                          and (schema_version >= 44 or signature not in WARNING_ACK_FUNCTIONS)
                          and (schema_version >= 42 or signature not in S2_FUNCTIONS)
                          and (schema_version >= 41 or signature not in GEOCODE_FUNCTIONS)}
    await conn.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")
    await conn.execute("GRANT USAGE,CREATE ON SCHEMA public TO odograph_migrate")
    await conn.execute(sql.SQL("REVOKE CREATE ON DATABASE {} FROM PUBLIC").format(
        sql.Identifier(conn.info.dbname)))
    for role in (CONTROL_ROLE, RUNTIME_ROLE, BOOTSTRAP_ROLE):
        ident = sql.Identifier(role)
        await conn.execute(sql.SQL("REVOKE ALL ON DATABASE {} FROM {}").format(
            sql.Identifier(conn.info.dbname), ident))
        await conn.execute(sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(
            sql.Identifier(conn.info.dbname), ident))
        await conn.execute(sql.SQL("REVOKE ALL ON SCHEMA public FROM {}").format(ident))
        await conn.execute(sql.SQL("GRANT USAGE ON SCHEMA public TO {}").format(ident))
    await conn.execute("ALTER SCHEMA odograph_service OWNER TO odograph_migrate")
    await conn.execute("REVOKE ALL ON SCHEMA odograph_service FROM PUBLIC")
    for table in contract_tables:
        ident = sql.Identifier("public", table)
        await conn.execute(sql.SQL("ALTER TABLE {} OWNER TO odograph_migrate").format(ident))
        await conn.execute(sql.SQL("REVOKE ALL ON {} FROM PUBLIC").format(ident))
        for role in (CONTROL_ROLE, RUNTIME_ROLE, BOOTSTRAP_ROLE):
            await conn.execute(sql.SQL("REVOKE ALL ON {} FROM {}").format(ident, sql.Identifier(role)))
            rights = _table_rights(role, table)
            if rights:
                await conn.execute(sql.SQL("GRANT {} ON {} TO {}").format(
                    sql.SQL(",".join(sorted(rights))), ident, sql.Identifier(role)))
    for table in OWNED_TABLES + PROTECTED_TABLES:
        if table not in contract_tables:
            continue
        ident = sql.Identifier("public", table)
        await conn.execute(sql.SQL("ALTER TABLE {} ENABLE ROW LEVEL SECURITY").format(ident))
        await conn.execute(sql.SQL("ALTER TABLE {} FORCE ROW LEVEL SECURITY").format(ident))
    for (role, table), columns in COLUMN_SELECT.items():
        if table not in contract_tables:
            continue
        await conn.execute(sql.SQL("GRANT SELECT ({}) ON {} TO {}").format(
            sql.SQL(",").join(map(sql.Identifier, columns)), sql.Identifier("public", table), sql.Identifier(role)))
    await conn.execute(sql.SQL("GRANT UPDATE ({}) ON public.accounts TO odograph_control").format(
        sql.SQL(",").join(map(sql.Identifier, _account_control_update_columns(schema_version)))))
    for table, sequence in await _sequences(conn):
        ident = sql.Identifier("public", sequence)
        await conn.execute(sql.SQL("REVOKE ALL ON SEQUENCE {} FROM PUBLIC,odograph_control,odograph_runtime,odograph_bootstrap").format(ident))
        for role in (CONTROL_ROLE, RUNTIME_ROLE, BOOTSTRAP_ROLE):
            if "INSERT" in _table_rights(role, table):
                await conn.execute(sql.SQL("GRANT USAGE ON SEQUENCE {} TO {}").format(ident, sql.Identifier(role)))
    for (table, name), (role, command, using, check) in _policy_contract(schema_version).items():
        if table not in contract_tables:
            continue
        ident = sql.Identifier("public", table)
        await conn.execute(sql.SQL("DROP POLICY IF EXISTS {} ON {}").format(sql.Identifier(name), ident))
        statement = sql.SQL("CREATE POLICY {} ON {} FOR {} TO {}").format(
            sql.Identifier(name), ident, sql.SQL(command), sql.Identifier(role))
        if using is not None:
            statement += sql.SQL(" USING ({})").format(sql.SQL(using))
        if check is not None:
            statement += sql.SQL(" WITH CHECK ({})").format(sql.SQL(check))
        await conn.execute(statement)
    for filename in FUNCTION_FILES:
        await conn.execute((SQL_DIR / filename).read_text())
    for function, role in contract_functions.items():
        owner = FUNCTION_OWNERS[function]
        await conn.execute(sql.SQL("ALTER FUNCTION {} OWNER TO {}").format(
            sql.SQL(function), sql.Identifier(owner)))
        revoked = "PUBLIC,odograph_control,odograph_runtime"
        if owner != BOOTSTRAP_ROLE:
            revoked += ",odograph_bootstrap"
        await conn.execute(sql.SQL("REVOKE ALL ON FUNCTION {} FROM " + revoked).format(sql.SQL(function)))
        await conn.execute(sql.SQL("GRANT EXECUTE ON FUNCTION {} TO {}").format(sql.SQL(function), sql.Identifier(role)))
    cur = await conn.execute("SELECT to_regprocedure(%s)", (LEGACY_ISSUE_FUNCTION,))
    if (await cur.fetchone())[0] is not None:
        await conn.execute(sql.SQL("REVOKE ALL ON FUNCTION {} FROM PUBLIC,{},{}").format(
            sql.SQL(LEGACY_ISSUE_FUNCTION), sql.Identifier(CONTROL_ROLE), sql.Identifier(RUNTIME_ROLE)))
    for table in ("managed_role_state", "recovery_metadata"):
        ident = sql.Identifier(STATE_SCHEMA, table)
        await conn.execute(sql.SQL("ALTER TABLE {} OWNER TO odograph_migrate").format(ident))
        await conn.execute(sql.SQL("REVOKE ALL ON {} FROM PUBLIC,odograph_control,odograph_runtime,odograph_bootstrap").format(ident))
    await conn.execute("GRANT USAGE ON SCHEMA odograph_service TO odograph_control,odograph_runtime")
    await conn.execute("GRANT SELECT ON odograph_service.recovery_metadata TO odograph_control,odograph_runtime")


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
    """Validate effective privileges and policies without fixing drift."""
    schema_version = await _installed_schema_version(conn)
    contract_tables = tuple(table for table in TABLES
                            if (schema_version >= 49 or table not in MOBILE_AUTHORIZATION_TABLES)
                            and (schema_version >= 48 or table not in API_GRANT_TABLES)
                            and (schema_version >= 44 or table not in WARNING_ACK_TABLES)
                            and (schema_version >= 42 or table not in S2_TABLES)
                            and (schema_version >= 41 or table not in GEOCODE_TABLES))
    contract_functions = {signature: caller for signature, caller in FUNCTIONS.items()
                          if (schema_version >= 50 or signature not in API_GRANT_LIST_FUNCTIONS)
                          and (schema_version >= 49 or signature not in MOBILE_AUTHORIZATION_FUNCTIONS)
                          and (schema_version >= 48 or signature not in API_GRANT_FUNCTIONS)
                          and (schema_version >= 47 or signature not in LIMIT_EDITOR_FUNCTIONS)
                          and (schema_version >= 44 or signature not in WARNING_ACK_FUNCTIONS)
                          and (schema_version >= 42 or signature not in S2_FUNCTIONS)
                          and (schema_version >= 41 or signature not in GEOCODE_FUNCTIONS)}
    account_update_columns = _account_control_update_columns(schema_version)
    cur = await conn.execute(
        "SELECT c.relname,pg_get_userbyid(c.relowner),c.relrowsecurity,c.relforcerowsecurity "
        "FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
        "WHERE n.nspname='public' AND c.relkind IN ('r','p','v','m','f') "
        "AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.objid=c.oid AND d.deptype='e')")
    rows = await cur.fetchall()
    found_tables = {row[0] for row in rows}
    _require_contract(found_tables == set(contract_tables),
        f"relation set: unexpected {sorted(found_tables - set(contract_tables))} missing {sorted(set(contract_tables) - found_tables)}")
    bad_relations = sorted(row[0] for row in rows
                           if row[1:] != (MIGRATE_ROLE, row[0] in OWNED_TABLES + PROTECTED_TABLES,
                                          row[0] in OWNED_TABLES + PROTECTED_TABLES))
    _require_contract(not bad_relations, f"relation ownership or RLS flags: {bad_relations}")
    await _check_contract_functions_exist(conn, contract_functions)
    cur = await conn.execute(
        "SELECT p.oid::regprocedure::text FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace "
        "WHERE p.prosecdef AND p.oid <> ALL(%s::regprocedure[]) "
        "AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.classid='pg_proc'::regclass "
        "AND d.objid=p.oid AND d.deptype='e') "
        "AND EXISTS (SELECT 1 FROM unnest(%s::text[]) role_name "
        "WHERE has_schema_privilege(role_name,n.oid,'USAGE') "
        "AND has_function_privilege(role_name,p.oid,'EXECUTE'))",
        (list(contract_functions), [CONTROL_ROLE, RUNTIME_ROLE]),
    )
    extra_functions = [row[0] for row in await cur.fetchall()]
    _require_contract(not extra_functions, f"extra security-definer function: {extra_functions}")
    legacy_issue = LEGACY_ISSUE_FUNCTION
    cur = await conn.execute(
        "SELECT r,has_function_privilege(r,to_regprocedure(%s),'EXECUTE') "
        "FROM unnest(%s::text[]) WITH ORDINALITY u(r,o) WHERE to_regprocedure(%s) IS NOT NULL ORDER BY o",
        (legacy_issue, [CONTROL_ROLE, RUNTIME_ROLE], legacy_issue))
    for role, allowed in await cur.fetchall():
        _require_contract(not allowed, f"legacy function privilege: {role} {legacy_issue}")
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
        (list(contract_tables), list(contract_tables), list(contract_tables),
         list(contract_functions), list(ALL_ROLES)))
    extra_grants = [row[0] for row in await cur.fetchall()]
    _require_contract(not extra_grants, f"table/column/sequence/function privilege: unexpected grant on {extra_grants}")
    cur = await conn.execute("SELECT tablename,policyname,roles,cmd,qual,with_check,permissive FROM pg_policies WHERE schemaname='public'")
    rows = await cur.fetchall()
    expected = _policy_contract(schema_version)
    found_policies = {(row[0], row[1]) for row in rows}
    _require_contract(found_policies == set(expected),
        f"policy set: unexpected {sorted(found_policies - set(expected))} missing {sorted(set(expected) - found_policies)}")
    for table, name, roles, command, using, check, permissive in rows:
        role, expected_command, expected_using, expected_check = expected[table, name]
        _require_contract(roles == [role] and command == expected_command and permissive == "PERMISSIVE",
            f"policy set: {table}.{name}")
        _require_contract(_policy_expression(using) == _policy_expression(expected_using),
            f"policy set: {table}.{name} using expression")
        _require_contract(_policy_expression(check) == _policy_expression(expected_check),
            f"policy set: {table}.{name} check expression")
    # Effective rights are fetched once per kind, then checked in the same
    # order and with the same messages as one query per object would.
    roles = (CONTROL_ROLE, RUNTIME_ROLE, BOOTSTRAP_ROLE)
    effective = await _effective_rights(conn, roles, contract_tables, contract_functions)
    for role in roles:
        _require_contract(effective.database.get(role) == (False, False), f"database or schema privilege: {role}")
        for table in contract_tables:
            rights = _table_rights(role, table)
            bad_privileges = [privilege for privilege in PRIVILEGES
                              if effective.table.get((role, table, privilege)) != (privilege in rights)]
            _require_contract(not bad_privileges, f"table privilege: {role} public.{table} {bad_privileges}")
            columns = effective.column.get((role, table))
            _require_contract(bool(columns), f"column privilege: {role} public.{table} missing")
            bad_columns = []
            for column, privilege, allowed in columns:
                expected_allowed = privilege in rights or (
                    privilege == "SELECT" and column in COLUMN_SELECT.get((role, table), ()))
                if privilege == "UPDATE" and role == CONTROL_ROLE and table == "accounts":
                    expected_allowed = "UPDATE" in rights or column in account_update_columns
                if allowed != expected_allowed:
                    bad_columns.append((column, privilege))
            _require_contract(not bad_columns, f"column privilege: {role} public.{table} {bad_columns}")
        for function, caller in contract_functions.items():
            _require_contract(effective.function.get((role, function)) == (role in (caller, FUNCTION_OWNERS[function])),
                              f"function privilege: {role} {function}")
        for table, sequence in effective.sequences:
            bad_privileges = [privilege for privilege in SEQUENCE_PRIVILEGES
                              if effective.sequence.get((role, sequence, privilege))
                              != (privilege == "USAGE" and "INSERT" in _table_rights(role, table))]
            _require_contract(not bad_privileges, f"sequence privilege: {role} public.{sequence} {bad_privileges}")
        for table in STATE_TABLES:
            bad_privileges = [privilege for privilege in PRIVILEGES
                              if effective.state.get((role, table, privilege))
                              != (privilege == "SELECT" and table == "recovery_metadata"
                                  and role in (RUNTIME_ROLE, CONTROL_ROLE))]
            _require_contract(not bad_privileges, f"table privilege: {role} {STATE_SCHEMA}.{table} {bad_privileges}")
    if "public.storage_usage_consistent()" in contract_functions:
        await _validate_storage_triggers(conn, schema_version)
    if "public.geocode_discover_page(bigint)" in contract_functions:
        await _validate_geocode_schema(conn, schema_version)
        await _validate_geocode_indexes(conn, schema_version)
    if schema_version >= 42 and "public.storage_find_replay(bigint,text,text,bytea,text)" in contract_functions:
        await _validate_s2_schema(conn, schema_version)
    specs = [spec for spec in _contract_function_specs(schema_version) if spec.signature in contract_functions]
    cur = await conn.execute(
        "SELECT s.signature,pg_get_userbyid(p.proowner),p.prosecdef,p.proconfig,p.prosrc,l.lanname,p.provolatile "
        "FROM unnest(%s::text[]) s(signature) JOIN pg_proc p ON p.oid=to_regprocedure(s.signature) "
        "JOIN pg_language l ON l.oid=p.prolang", ([spec.signature for spec in specs],))
    definitions = {row[0]: row[1:] for row in await cur.fetchall()}
    sources = {}
    for spec in specs:
        function = spec.signature
        source_dir = MIGRATIONS_DIR if spec.source.endswith(".sql") and spec.source[0].isdigit() else SQL_DIR
        path = source_dir / spec.source
        if path not in sources:
            sources[path] = path.read_text()
        body = _function_body(sources[path], function)
        _require_contract(definitions.get(function) == (
            spec.owner, spec.security_definer, ["search_path=pg_catalog, pg_temp"], body,
            spec.language, spec.volatility),
            f"function definition: {function}")


@dataclass(frozen=True)
class _EffectiveRights:
    database: dict
    table: dict
    column: dict
    function: dict
    sequences: list
    sequence: dict
    state: dict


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
        "SELECT r,c.relname,a.attname,p,has_column_privilege(r,c.oid,a.attnum,p) "
        "FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
        "JOIN pg_attribute a ON a.attrelid=c.oid AND a.attnum>0 AND NOT a.attisdropped "
        "CROSS JOIN unnest(%s::text[]) r "
        "CROSS JOIN unnest(ARRAY['SELECT','INSERT','UPDATE','REFERENCES']) WITH ORDINALITY q(p,o) "
        "WHERE n.nspname='public' AND c.relname=ANY(%s) AND c.relkind IN ('r','p','v','m','f') "
        "ORDER BY c.relname,a.attnum,q.o", (roles, list(tables)))
    column = {}
    for role, name, attribute, privilege, allowed in await cur.fetchall():
        column.setdefault((role, name), []).append((attribute, privilege, allowed))
    cur = await conn.execute(
        "SELECT r,f,has_function_privilege(r,to_regprocedure(f),'EXECUTE') "
        "FROM unnest(%s::text[]) r CROSS JOIN unnest(%s::text[]) f "
        "WHERE to_regprocedure(f) IS NOT NULL", (roles, list(functions)))
    function = {tuple(row[:2]): row[2] for row in await cur.fetchall()}
    sequences = await _sequences(conn)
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
        "WHERE n.nspname=%s AND c.relname=ANY(%s) AND c.relkind='r'",
        (roles, list(PRIVILEGES), STATE_SCHEMA, list(STATE_TABLES)))
    state = {tuple(row[:3]): row[3] for row in await cur.fetchall()}
    return _EffectiveRights(database, table, column, function, sequences, sequence, state)


async def _validate_s2_schema(conn, schema_version: int = 46) -> None:
    limit_modes = schema_version >= 46
    columns = {
        "storage_policy": ("id", "account_default_bytes", "raw_default_bytes",
                           "enhancement_default_bytes", "instance_budget_bytes",
                           "instance_reserve_bytes"),
        "storage_grants": ("account_id", "account_limit_bytes", "raw_limit_bytes",
                           "enhancement_limit_bytes") + (("limit_mode",) if limit_modes else ()),
        "storage_quota_baseline": ("account_id", "transaction_id", "actual_bytes",
                                   "reserved_bytes", "raw_bytes", "enhancement_bytes"),
        "raw_replay_receipts": ("account_id", "raw_message_id", "namespace_kind",
                                "namespace_key", "payload_sha256"),
    }
    cur = await conn.execute(
        "SELECT c.relname,a.attname,format_type(a.atttypid,a.atttypmod),a.attnotnull,"
        "pg_get_expr(d.adbin,d.adrelid),a.attidentity,a.attgenerated "
        "FROM pg_attribute a JOIN pg_class c ON c.oid=a.attrelid "
        "LEFT JOIN pg_attrdef d ON d.adrelid=a.attrelid AND d.adnum=a.attnum "
        "WHERE c.relnamespace='public'::regnamespace AND a.attnum>0 AND NOT a.attisdropped "
        "AND (c.relname=ANY(%s) OR "
        "(c.relname='trips' AND a.attname='snap_capacity_needed_bytes')) "
        "ORDER BY c.relname,a.attnum", (list(columns),))
    found = {}
    for table, name, data_type, required, default, identity, generated in await cur.fetchall():
        found.setdefault(table, []).append((name, data_type, required, default, identity, generated))
    _require_contract({name: tuple(row[0] for row in found.get(name, ()))
                       for name in columns} == columns, "S2 column set")
    _require_contract(found.get("trips") == [
        ("snap_capacity_needed_bytes", "bigint", True, "0", "", "")],
        "S2 snap capacity column")
    # Limits are optional from schema 46: NULL means no limit for that measure.
    limits_required = not limit_modes
    expected_types = {
        "storage_policy": (("smallint", True),) + (("bigint", limits_required),) * 3 + (("bigint", True),) * 2,
        "storage_grants": (("bigint", True),) + (("bigint", limits_required),) * 3
            + ((("text", True),) if limit_modes else ()),
        "storage_quota_baseline": tuple((data_type, True) for data_type in
                                        ("bigint", "xid8") + ("bigint",) * 4),
        "raw_replay_receipts": tuple((data_type, True) for data_type in
                                     ("bigint", "bigint", "text", "text", "bytea")),
    }
    for table, expected in expected_types.items():
        _require_contract(tuple((row[1], row[2], row[3], row[4], row[5])
                                for row in found[table]) ==
                          tuple((data_type, required, None, "", "") for data_type, required in expected),
                          f"S2 column definition: {table}")
    constraints = {
        "raw_messages_account_id_id_key": "UNIQUE (account_id, id)",
        "raw_replay_receipts_account_id_raw_message_id_fkey":
            "FOREIGN KEY (account_id, raw_message_id) REFERENCES raw_messages(account_id, id) ON DELETE CASCADE",
        "raw_replay_receipts_namespace_key_check": "CHECK ((namespace_key <> ''::text))",
        "raw_replay_receipts_namespace_kind_check":
            "CHECK ((namespace_kind = ANY (ARRAY['device'::text, 'credential'::text])))",
        "raw_replay_receipts_payload_sha256_check": "CHECK ((octet_length(payload_sha256) = 32))",
        "raw_replay_receipts_pkey": "PRIMARY KEY (account_id, raw_message_id)",
        "storage_grants_account_id_fkey": "FOREIGN KEY (account_id) REFERENCES accounts(id) ON DELETE CASCADE",
        "storage_grants_account_limit_bytes_check": "CHECK ((account_limit_bytes > 0))",
        "storage_grants_check": "CHECK ((raw_limit_bytes <= account_limit_bytes))",
        "storage_grants_check1": "CHECK ((enhancement_limit_bytes <= account_limit_bytes))",
        "storage_grants_enhancement_limit_bytes_check": "CHECK ((enhancement_limit_bytes > 0))",
        "storage_grants_pkey": "PRIMARY KEY (account_id)",
        "storage_grants_raw_limit_bytes_check": "CHECK ((raw_limit_bytes > 0))",
        "storage_policy_account_default_bytes_check": "CHECK ((account_default_bytes > 0))",
        "storage_policy_check": "CHECK ((raw_default_bytes <= account_default_bytes))",
        "storage_policy_check1": "CHECK ((enhancement_default_bytes <= account_default_bytes))",
        "storage_policy_check2": "CHECK ((instance_reserve_bytes < instance_budget_bytes))",
        "storage_policy_enhancement_default_bytes_check": "CHECK ((enhancement_default_bytes > 0))",
        "storage_policy_id_check": "CHECK ((id = 1))",
        "storage_policy_instance_budget_bytes_check": "CHECK ((instance_budget_bytes > 0))",
        "storage_policy_instance_reserve_bytes_check": "CHECK ((instance_reserve_bytes > 0))",
        "storage_policy_pkey": "PRIMARY KEY (id)",
        "storage_policy_raw_default_bytes_check": "CHECK ((raw_default_bytes > 0))",
        "storage_quota_baseline_account_id_fkey": "FOREIGN KEY (account_id) REFERENCES accounts(id) ON DELETE CASCADE",
        "storage_quota_baseline_pkey": "PRIMARY KEY (account_id)",
        "trips_snap_capacity_needed_bytes_check": "CHECK ((snap_capacity_needed_bytes >= 0))",
    }
    if limit_modes:
        constraints.update({
            "storage_policy_sublimit_check":
                "CHECK (((account_default_bytes IS NOT NULL) OR "
                "((raw_default_bytes IS NULL) AND (enhancement_default_bytes IS NULL))))",
            "storage_grants_limit_mode_check":
                "CHECK ((limit_mode = ANY (ARRAY['default'::text, 'custom'::text, 'unlimited'::text])))",
            "storage_grants_sublimit_check":
                "CHECK (((account_limit_bytes IS NOT NULL) OR "
                "((raw_limit_bytes IS NULL) AND (enhancement_limit_bytes IS NULL))))",
            "storage_grants_mode_limit_check":
                "CHECK ((((limit_mode <> 'unlimited'::text) OR (account_limit_bytes IS NULL)) AND "
                "((limit_mode <> 'custom'::text) OR (account_limit_bytes IS NOT NULL))))",
        })
    cur = await conn.execute(
        "SELECT co.conname,pg_get_constraintdef(co.oid),co.convalidated,co.condeferrable,co.condeferred "
        "FROM pg_constraint co JOIN pg_class c ON c.oid=co.conrelid "
        "WHERE c.relnamespace='public'::regnamespace AND (c.relname=ANY(%s) "
        "OR co.conname IN ('raw_messages_account_id_id_key','trips_snap_capacity_needed_bytes_check'))",
        (list(columns),))
    found_constraints = {name: (definition, valid, deferrable, deferred)
                         for name, definition, valid, deferrable, deferred in await cur.fetchall()}
    _require_contract(found_constraints == {name: (definition, True, False, False)
                                            for name, definition in constraints.items()},
                      "S2 constraint definition")
    index_definitions = {
        "raw_messages_account_id_id_key":
            "CREATE UNIQUE INDEX raw_messages_account_id_id_key ON public.raw_messages USING btree (account_id, id)",
        "raw_replay_receipts_lookup_idx":
            "CREATE INDEX raw_replay_receipts_lookup_idx ON public.raw_replay_receipts USING btree (account_id, namespace_kind, namespace_key, payload_sha256)",
        "raw_replay_receipts_pkey":
            "CREATE UNIQUE INDEX raw_replay_receipts_pkey ON public.raw_replay_receipts USING btree (account_id, raw_message_id)",
        "storage_grants_pkey": "CREATE UNIQUE INDEX storage_grants_pkey ON public.storage_grants USING btree (account_id)",
        "storage_policy_pkey": "CREATE UNIQUE INDEX storage_policy_pkey ON public.storage_policy USING btree (id)",
        "storage_quota_baseline_pkey":
            "CREATE UNIQUE INDEX storage_quota_baseline_pkey ON public.storage_quota_baseline USING btree (account_id)",
        "trips_snap_capacity_pending_idx":
            "CREATE INDEX trips_snap_capacity_pending_idx ON public.trips USING btree (account_id) "
            "WHERE (snap_capacity_needed_bytes > 0)",
    }
    cur = await conn.execute(
        "SELECT c.relname,pg_get_userbyid(c.relowner),i.indisvalid,i.indisready,i.indislive,"
        "pg_get_indexdef(c.oid) FROM pg_index i JOIN pg_class c ON c.oid=i.indexrelid "
        "JOIN pg_class t ON t.oid=i.indrelid WHERE t.relname=ANY(%s) "
        "OR c.relname IN ('raw_messages_account_id_id_key','trips_snap_capacity_pending_idx')",
        (list(columns),))
    rows = await cur.fetchall()
    _require_contract({row[0] for row in rows} == set(index_definitions), "S2 index set")
    for name, owner, valid, ready, live, definition in rows:
        _require_contract((owner, valid, ready, live, definition) ==
                          (MIGRATE_ROLE, True, True, True, index_definitions[name]),
                          f"S2 index definition: {name}")


async def _validate_geocode_schema(conn, schema_version: int = 44) -> None:
    columns = {
        "geocode_retry": (
            ("account_id", "bigint", True, None),
            ("rounded_lat", "numeric(8,4)", True, None),
            ("rounded_lon", "numeric(8,4)", True, None),
            ("attempted_at", "timestamp with time zone", False, None),
            ("next_attempt_at", "timestamp with time zone", True, "now()"),
            ("failure_count", "integer", True, "0"),
            ("failure_reason", "geocode_failure_reason", False, None),
            *((("capacity_paused", "boolean", True, "false"),
               ("capacity_needed_bytes", "bigint", True, "0")) if schema_version >= 42 else ()),
        ),
        "geocode_discovery": (
            ("account_id", "bigint", True, None),
            ("cursor_trip_id", "bigint", True, "0"),
            ("generation", "bigint", True, "1"),
            ("round_generation", "bigint", True, "1"),
            ("scanned_generation", "bigint", True, "0"),
            ("last_unit", "geocode_work_unit", True, "'coordinate'::geocode_work_unit"),
            *(((("capacity_paused", "boolean", True, "false"),) if schema_version >= 42 else ())),
        ),
        "trips": (("geocode_generation", "bigint", True, "1"),),
        "tracking_devices": (("geocode_generation", "bigint", True, "1"),),
    }
    cur = await conn.execute(
        "SELECT c.relname,a.attname,format_type(a.atttypid,a.atttypmod),a.attnotnull,"
        "pg_get_expr(d.adbin,d.adrelid),a.attidentity,a.attgenerated "
        "FROM pg_attribute a JOIN pg_class c ON c.oid=a.attrelid "
        "LEFT JOIN pg_attrdef d ON d.adrelid=a.attrelid AND d.adnum=a.attnum "
        "WHERE c.relnamespace='public'::regnamespace AND a.attnum>0 AND NOT a.attisdropped "
        "AND (c.relname=ANY(%s) OR (c.relname IN ('trips','tracking_devices') AND a.attname='geocode_generation')) "
        "ORDER BY c.relname,a.attnum", (list(GEOCODE_TABLES),))
    found = {table: [] for table in columns}
    for table, *definition in await cur.fetchall():
        found[table].append(tuple(definition))
    for table, expected in columns.items():
        _require_contract(found[table] == [row + ("", "") for row in expected],
                          f"geocode column definition: public.{table}")
    constraints = {
        "geocode_retry_account_id_fkey": ("geocode_retry", "FOREIGN KEY (account_id) REFERENCES accounts(id) ON DELETE CASCADE"),
        "geocode_retry_pkey": ("geocode_retry", "PRIMARY KEY (account_id, rounded_lat, rounded_lon)"),
        "geocode_retry_failure_count_check": ("geocode_retry", "CHECK (((failure_count >= 0) AND (failure_count <= 31)))"),
        "geocode_discovery_account_id_fkey": ("geocode_discovery", "FOREIGN KEY (account_id) REFERENCES accounts(id) ON DELETE CASCADE"),
        "geocode_discovery_pkey": ("geocode_discovery", "PRIMARY KEY (account_id)"),
        "geocode_discovery_cursor_trip_id_check": ("geocode_discovery", "CHECK ((cursor_trip_id >= 0))"),
        "geocode_discovery_generation_check": ("geocode_discovery", "CHECK ((generation > 0))"),
        "geocode_discovery_round_generation_check": ("geocode_discovery", "CHECK ((round_generation > 0))"),
        "geocode_discovery_scanned_generation_check": ("geocode_discovery", "CHECK ((scanned_generation >= 0))"),
        "trips_geocode_generation_check": ("trips", "CHECK ((geocode_generation > 0))"),
        "tracking_devices_geocode_generation_check": ("tracking_devices", "CHECK ((geocode_generation > 0))"),
    }
    if schema_version >= 42:
        constraints["geocode_retry_capacity_needed_bytes_check"] = (
            "geocode_retry", "CHECK ((capacity_needed_bytes >= 0))")
    for axis, limit in (("lat", 90), ("lon", 180)):
        constraints[f"geocode_retry_rounded_{axis}_check"] = (
            "geocode_retry", f"CHECK (((rounded_{axis} >= ('-{limit}'::integer)::numeric) "
            f"AND (rounded_{axis} <= ({limit})::numeric)))")
    cur = await conn.execute(
        "SELECT co.conname,c.relname,pg_get_constraintdef(co.oid),co.convalidated,"
        "co.condeferrable,co.condeferred,co.connoinherit "
        "FROM pg_constraint co JOIN pg_class c ON c.oid=co.conrelid "
        "WHERE c.relnamespace='public'::regnamespace "
        "AND (c.relname=ANY(%s) OR co.conname IN ('trips_geocode_generation_check','tracking_devices_geocode_generation_check'))",
        (list(GEOCODE_TABLES),))
    found_constraints = {name: tuple(definition) for name, *definition in await cur.fetchall()}
    _require_contract(found_constraints == {
        name: definition + (True, False, False, not definition[1].startswith("CHECK"))
        for name, definition in constraints.items()
    }, "geocode constraint definition")
    cur = await conn.execute(
        "SELECT t.typname,e.enumlabel FROM pg_type t JOIN pg_enum e ON e.enumtypid=t.oid "
        "WHERE t.typnamespace='public'::regnamespace AND t.typname=ANY(%s) "
        "ORDER BY t.typname,e.enumsortorder", (["geocode_failure_reason", "geocode_work_unit"],))
    _require_contract(await cur.fetchall() == [
        ("geocode_failure_reason", reason) for reason in ("http", "transport", "parse", "source_changed")
    ] + [("geocode_work_unit", unit) for unit in ("discovery", "coordinate")], "geocode enum definition")


async def _validate_geocode_indexes(conn, schema_version: int = 44) -> None:
    definitions = {
        "geocode_retry_pkey": "CREATE UNIQUE INDEX geocode_retry_pkey ON public.geocode_retry "
            "USING btree (account_id, rounded_lat, rounded_lon)",
        "geocode_discovery_pkey": "CREATE UNIQUE INDEX geocode_discovery_pkey ON public.geocode_discovery "
            "USING btree (account_id)",
        "geocode_retry_due_idx": "CREATE INDEX geocode_retry_due_idx ON public.geocode_retry "
            "USING btree (account_id, next_attempt_at, attempted_at NULLS FIRST, rounded_lat, rounded_lon)",
        "trips_geocode_discovery_idx": "CREATE INDEX trips_geocode_discovery_idx ON public.trips "
            "USING btree (account_id, id)",
    }
    if schema_version >= 42:
        definitions["geocode_retry_capacity_paused_idx"] = (
            "CREATE INDEX geocode_retry_capacity_paused_idx ON public.geocode_retry "
            "USING btree (account_id) WHERE capacity_paused")
    for endpoint in ("start", "end"):
        name = "trips_geocode_" + endpoint + "_idx"
        definitions[name] = (
            f"CREATE INDEX {name} ON public.trips USING btree (account_id, "
            f"round((st_y(({endpoint}_geom)::geometry))::numeric, 4), "
            f"round((st_x(({endpoint}_geom)::geometry))::numeric, 4), id) "
            f"WHERE (({endpoint}_geom IS NOT NULL) AND ({endpoint}_place_id IS NULL))")
    cur = await conn.execute(
        "SELECT c.relname,pg_get_userbyid(c.relowner),i.indisvalid,i.indisready,i.indislive,"
        "i.indisprimary,pg_get_indexdef(c.oid) FROM pg_index i "
        "JOIN pg_class c ON c.oid=i.indexrelid JOIN pg_class t ON t.oid=i.indrelid "
        "WHERE c.relnamespace='public'::regnamespace "
        "AND (t.relname=ANY(%s) OR c.relname=ANY(%s))",
        (list(GEOCODE_TABLES), list(definitions)),
    )
    rows = await cur.fetchall()
    found = {row[0] for row in rows}
    _require_contract(found == set(definitions),
        f"geocode index set: unexpected {sorted(found - set(definitions))} "
        f"missing {sorted(set(definitions) - found)}")
    for name, owner, valid, ready, live, primary, definition in rows:
        _require_contract((owner, valid, ready, live, primary, definition) ==
                          (MIGRATE_ROLE, True, True, True, name.endswith("_pkey"), definitions[name]),
                          f"geocode index definition: {name}")


async def _validate_storage_triggers(conn, schema_version: int = 44) -> None:
    expected = {}
    charged_tables = tuple(table for table in OWNED_TABLES
                           if (schema_version >= 44 or table not in WARNING_ACK_TABLES)
                           and (schema_version >= 41 or table not in GEOCODE_TABLES))
    if schema_version >= 41:
        charged_tables += GEOCODE_PROTECTED_TABLES
    if schema_version >= 42:
        charged_tables += ("raw_replay_receipts",)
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
    })
    if schema_version >= 42:
        expected.update({
            ("accounts", "a_storage_grant_account"):
                ("storage_grant_account", 5, (), False, False, None, None),
            ("account_usage", "storage_capture_quota_baseline"):
                ("storage_capture_quota_baseline", 23, (), False, False, None, None),
            ("account_usage", "storage_ceiling_final"):
                ("storage_check_ceiling", 21, (), True, True, None, None),
        })
    if schema_version >= 41 and "public.geocode_discover_page(bigint)" in FUNCTIONS:
        expected["trips", "geocode_trip_generation"] = (
            "geocode_trip_generation", 23, (), False, False, None, None)
        expected["tracking_devices", "geocode_device_generation"] = (
            "geocode_device_generation", 23, (), False, False, None, None)
        expected["accounts", "z_geocode_account_init"] = (
            "geocode_account_init", 5, (), False, False, None, None)
        for table in ("trips", "tracking_devices"):
            for event, kind, old_table, new_table in (
                ("insert", 4, None, "geocode_new_rows"),
                ("update", 16, "geocode_old_rows", "geocode_new_rows"),
                ("delete", 8, "geocode_old_rows", None),
            ):
                expected[table, "geocode_intents_" + event] = (
                    "geocode_endpoint_intents", kind, (), False, False, old_table, new_table)
        expected["geocode_cache", "geocode_intents_delete"] = (
            "geocode_endpoint_intents", 8, (), False, False, "geocode_old_rows", None)
    cur = await conn.execute(
        "SELECT c.relname,t.tgname,p.proname,t.tgtype,"
        "ARRAY(SELECT a.attname FROM pg_attribute a WHERE a.attrelid=t.tgrelid "
        "AND a.attnum=ANY(t.tgattr) ORDER BY a.attnum),"
        "t.tgdeferrable,t.tginitdeferred,t.tgenabled,t.tgnargs,t.tgqual IS NULL,"
        "p.pronamespace='public'::regnamespace,t.tgconstraint<>0,t.tgoldtable,t.tgnewtable "
        "FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid "
        "JOIN pg_proc p ON p.oid=t.tgfoid WHERE NOT t.tgisinternal "
        "AND c.relnamespace='public'::regnamespace AND c.relname=ANY(%s)",
        (list(table for table in TABLES
              if (schema_version >= 49 or table not in MOBILE_AUTHORIZATION_TABLES)
              and (schema_version >= 48 or table not in API_GRANT_TABLES)
              and (schema_version >= 44 or table not in WARNING_ACK_TABLES)
              and (schema_version >= 42 or table not in S2_TABLES)
              and (schema_version >= 41 or table not in GEOCODE_TABLES)),))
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


def _function_body(source: str, signature: str) -> str:
    name, arguments = signature.rstrip(")").split("(", 1)
    wanted = arguments.split(",") if arguments else []
    definitions = re.finditer(
        rf"CREATE (?:OR REPLACE )?FUNCTION {re.escape(name)}\((.*?)\)"
        rf".*?AS\s+(\$[a-z_]*\$)(.*?)\2", source, re.S | re.I)
    for definition in definitions:
        params = definition.group(1).split(",") if definition.group(1).strip() else []
        types = [re.split(r"\s+DEFAULT\s+|\s*=\s*", param.strip(), flags=re.I)[0]
                 .split()[-1] for param in params]
        if types == wanted:
            return definition.group(3)
    raise _ContractMismatch("application database security contract mismatch: function source " + signature)


@asynccontextmanager
async def role_setup_connection(database_url: str):
    """One transaction that may set up roles, alone among all processes."""
    try:
        async with await _SafeConnection.connect(database_url) as conn:
            await conn.execute("SELECT pg_advisory_xact_lock(%s)", (ROLE_SETUP_ADVISORY_LOCK_KEY,))
            yield conn
    except (_RolesUsedElsewhere, _ContractMismatch, SchemaRefusedError):
        raise
    except Exception:
        raise RoleSetupError("application database setup failed") from None


async def apply_application_roles(conn, *, restoring: bool = False,
                                  storage_config=None) -> ManagedRoleState:
    """The plain step behind prepare_application_roles, which first refuses a
    database this release does not support."""
    schema_version = await _installed_schema_version(conn)
    cur = await conn.execute("SELECT security_contract_version FROM public.instance_state WHERE id=1")
    _require_contract(await cur.fetchone() == (CONTRACT_VERSION,), "security contract version")
    cur = await conn.execute("SELECT to_regclass('odograph_service.managed_role_state')")
    new = (await cur.fetchone())[0] is None
    if new or restoring:
        await _check_role_database_ownership(conn)
    if new:
        _require(not restoring)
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
    state = await _load_state(conn)
    if new or restoring:
        await _identities(conn)
        # ALTER ROLE locks shared catalog rows. Recheck after any
        # concurrent setup commits, before changing its credentials.
        await _check_role_database_ownership(conn)
        if restoring:
            await _check_contract_functions_exist(
                conn, (spec.signature for spec in FUNCTION_SPECS
                       if spec.signature in FUNCTIONS and spec.source not in FUNCTION_FILES
                       and (schema_version >= 50 or spec.signature not in API_GRANT_LIST_FUNCTIONS)
                       and (schema_version >= 49 or spec.signature not in MOBILE_AUTHORIZATION_FUNCTIONS)
                       and (schema_version >= 48 or spec.signature not in API_GRANT_FUNCTIONS)
                       and (schema_version >= 47 or spec.signature not in LIMIT_EDITOR_FUNCTIONS)
                       and (schema_version >= 44 or spec.signature not in WARNING_ACK_FUNCTIONS)
                       and (schema_version >= 42 or spec.signature not in S2_FUNCTIONS)
                       and (schema_version >= 41 or spec.signature not in GEOCODE_FUNCTIONS)))
        for role, password in ((CONTROL_ROLE, state.control_password), (RUNTIME_ROLE, state.runtime_password)):
            verifier = conn.pgconn.encrypt_password(password.encode(), role.encode(), b"scram-sha-256").decode()
            await conn.execute(sql.SQL("ALTER ROLE {} LOGIN PASSWORD {}").format(sql.Identifier(role), sql.Literal(verifier)))
        await _provision(conn)
    if restoring:
        await _revoke_restored_security_state(conn)
    await validate_application_contract(conn, state)
    if "public.storage_usage_consistent()" in FUNCTIONS:
        if restoring:
            await conn.execute("SELECT public.reconcile_storage_usage()")
        cur = await conn.execute("SELECT public.storage_usage_consistent()")
        _require_contract(await cur.fetchone() == (True,), "storage accounting data")
    if schema_version >= 42:
        await _check_storage_grants(conn)
    if schema_version >= 46:
        cur = await conn.execute(
            "SELECT NOT EXISTS(SELECT 1 FROM public.accounts a JOIN public.storage_grants g "
            "ON g.account_id=a.id WHERE a.is_admin AND g.limit_mode<>'unlimited')")
        _require_contract(await cur.fetchone() == (True,), "administrator storage grant")
    if storage_config is not None and schema_version >= 42:
        await conn.execute(
            "SELECT public.storage_configure_limits(%s,%s,%s,%s,%s)",
            (storage_config.storage_account_limit_bytes,
             storage_config.storage_raw_limit_bytes,
             storage_config.storage_enhancement_limit_bytes,
             storage_config.storage_instance_budget_bytes,
             storage_config.storage_instance_reserve_bytes),
        )
    if schema_version >= 46:
        # After any configured change, so a new default never refuses startup.
        await _check_storage_grants(conn)
        cur = await conn.execute(
            "SELECT NOT EXISTS(SELECT 1 FROM public.storage_grants g "
            "CROSS JOIN public.storage_policy p WHERE p.id=1 AND g.limit_mode='default' "
            "AND (g.account_limit_bytes IS DISTINCT FROM p.account_default_bytes "
            "OR g.raw_limit_bytes IS DISTINCT FROM p.raw_default_bytes "
            "OR g.enhancement_limit_bytes IS DISTINCT FROM p.enhancement_default_bytes))")
        _require_contract(await cur.fetchone() == (True,), "default storage grant policy")
    if schema_version >= 47:
        # Custom sub-limits follow the policy, clamped to the custom limit.
        cur = await conn.execute(
            "SELECT NOT EXISTS(SELECT 1 FROM public.storage_grants g "
            "CROSS JOIN public.storage_policy p WHERE p.id=1 AND g.limit_mode='custom' "
            "AND (g.raw_limit_bytes IS DISTINCT FROM CASE WHEN p.raw_default_bytes IS NULL "
            "THEN NULL ELSE LEAST(p.raw_default_bytes,g.account_limit_bytes) END "
            "OR g.enhancement_limit_bytes IS DISTINCT FROM CASE WHEN p.enhancement_default_bytes "
            "IS NULL THEN NULL ELSE LEAST(p.enhancement_default_bytes,g.account_limit_bytes) END))")
        _require_contract(await cur.fetchone() == (True,), "custom storage grant policy")
    return state


async def prepare_application_roles(database_url: str, *, restoring: bool = False,
                                    storage_config=None) -> ManagedRoleState:
    async with role_setup_connection(database_url) as conn:
        # Before any contract check or write: another release may have changed
        # what those checks expect.
        await check_database_schema(conn)
        return await apply_application_roles(conn, restoring=restoring, storage_config=storage_config)


@asynccontextmanager
async def application_role_pools(database_url: str, *, storage_config=None):
    state = await prepare_application_roles(database_url, storage_config=storage_config)
    async with open_role_pools(database_url, state) as pools:
        yield pools


@asynccontextmanager
async def open_role_pools(database_url: str, state: ManagedRoleState):
    pools = []
    try:
        for role in (CONTROL_ROLE, RUNTIME_ROLE):
            async def validate(conn, expected_role=role):
                async with conn.transaction():
                    cur = await conn.execute("SELECT session_user,current_user,current_database(),NULLIF(current_setting('app.account_id',true),'')")
                    _require(await cur.fetchone() == (expected_role, expected_role, state.database_name, None))
                    await check_runtime_privileges(conn)
                    await validate_application_contract(conn, state)
            async def configure(conn, validate=validate):
                # The outer transaction commits the setting, leaving the connection idle.
                async with conn.transaction():
                    await disable_session_jit(conn)
                    await validate(conn)
            conninfo = role_conninfo(database_url, state, role)
            async with await _SafeConnection.connect(conninfo) as conn:
                await validate(conn)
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
