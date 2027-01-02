"""The contract's data, and the rules for changing it with a migration."""
from __future__ import annotations

import hashlib
import re

import pytest

from app import application_roles as roles
from app.account_context import CONTROL_ROLE, MIGRATE_ROLE, RUNTIME_ROLE
from app.db import MIGRATIONS_DIR, known_migrations
from app.role_setup import BOOTSTRAP_ROLE

FIRST_2_0 = 100
ROLES = {CONTROL_ROLE, MIGRATE_ROLE, RUNTIME_ROLE, BOOTSTRAP_ROLE}

# One row per migration that ships a change to scripts/sql, with the digest of
# the files as that migration left them. An upgraded install installs the files
# only when it migrates, so a change needs a migration of its own, which may be
# a header alone. Add a row; never edit one.
FUNCTION_FILE_DIGESTS = (
    (52, "8226cf87dae782c5cb1b5601dd468f50a247b7048aa9511c5749c5c0e4fc5b81"),
)


def _function_files_digest(directory=None) -> str:
    digest = hashlib.sha256()
    for name in roles.FUNCTION_FILES:
        digest.update(name.encode() + b"\0" + ((directory or roles.SQL_DIR) / name).read_bytes() + b"\0")
    return digest.hexdigest()


def _function_file_problem(rows, current, known) -> str | None:
    numbers = [number for number, _ in rows]
    if len(set(numbers)) != len(numbers) or len({digest for _, digest in rows}) != len(rows):
        return "a migration number or digest is listed twice"
    if not set(numbers) <= set(known):
        return "a listed migration does not exist"
    if rows[-1][1] != current:
        return "scripts/sql changed without a new migration"
    return None


def test_a_changed_function_file_ships_with_a_migration(tmp_path):
    known = known_migrations()
    assert _function_file_problem(FUNCTION_FILE_DIGESTS, _function_files_digest(), known) is None, (
        "add a migration and its row to FUNCTION_FILE_DIGESTS")

    for name in roles.FUNCTION_FILES:
        (tmp_path / name).write_bytes((roles.SQL_DIR / name).read_bytes())
    assert _function_files_digest(tmp_path) == _function_files_digest()
    with (tmp_path / roles.FUNCTION_FILES[-1]).open("a") as file:
        file.write("-- changed\n")
    changed = _function_files_digest(tmp_path)
    assert "without a new migration" in _function_file_problem(FUNCTION_FILE_DIGESTS, changed, known)
    # The same number again, one that is not there, and a new one, which may be
    # a 1.x number below 100.
    shipped = FUNCTION_FILE_DIGESTS[-1][0]
    assert "twice" in _function_file_problem((*FUNCTION_FILE_DIGESTS, (shipped, changed)), changed, known)
    assert "does not exist" in _function_file_problem((*FUNCTION_FILE_DIGESTS, (53, changed)), changed, known)
    assert _function_file_problem((*FUNCTION_FILE_DIGESTS, (53, changed)), changed, known | {53}) is None


# Ownership, policies and grants belong to the contract, which the app applies
# after the migrations. In a migration they would be a second source for them.
RIGHTS_STATEMENT = re.compile(
    r"\b(?:GRANT|REVOKE|OWNER\s+TO|(?:CREATE|ALTER|DROP)\s+POLICY|ROW\s+LEVEL\s+SECURITY|"
    r"(?:REASSIGN|DROP)\s+OWNED|(?:CREATE|ALTER|DROP)\s+(?:ROLE|USER|GROUP)|AUTHORIZATION|"
    r"SET\s+(?:(?:LOCAL|SESSION)\s+)?ROLE)\b", re.I)
SQL_TOKEN = re.compile(r"--[^\n]*|/\*.*?\*/|'(?:[^']|'')*'|\"(?:[^\"]|\"\")*\"", re.S)


def _rights_statements(text: str) -> list[str]:
    """Statements about rights, outside comments and quoted text. The body of a
    dollar-quoted block counts, since a DO block can run them."""
    code = SQL_TOKEN.sub(lambda token: " " if token.group()[0] in "-/" else "''", text)
    return RIGHTS_STATEMENT.findall(code)


def test_2_0_migrations_carry_no_ownership_policy_or_grant():
    paths = [path for path in MIGRATIONS_DIR.glob("*.sql") if int(path.name.split("_", 1)[0]) >= FIRST_2_0]
    assert paths
    assert {path.name: found for path in paths if (found := _rights_statements(path.read_text()))} == {}


@pytest.mark.parametrize("statement", [
    "GRANT SELECT ON public.trips TO odograph_runtime;",
    "revoke all on function public.f() from public;",
    "ALTER TABLE public.trips OWNER TO odograph_migrate;",
    "ALTER TABLE public.trips OWNER\n  TO odograph_migrate;",
    "CREATE POLICY p ON public.trips USING (true);",
    "ALTER POLICY p ON public.trips USING (true);",
    "DROP POLICY p ON public.trips;",
    "ALTER TABLE public.trips ENABLE ROW LEVEL SECURITY;",
    "ALTER TABLE public.trips NO FORCE ROW LEVEL SECURITY;",
    "DROP OWNED BY odograph_runtime;",
    "ALTER ROLE odograph_runtime SUPERUSER;",
    "CREATE SCHEMA extra AUTHORIZATION odograph_migrate;",
    "SET LOCAL ROLE odograph_migrate;",
    "DO $$ BEGIN GRANT SELECT ON public.trips TO odograph_runtime; END $$;",
    "SELECT '--'; GRANT SELECT ON public.trips TO odograph_runtime;",
])
def test_a_rights_statement_in_a_migration_is_refused(statement):
    assert _rights_statements("-- migration-class: additive\n" + statement)


def test_words_about_rights_in_comments_and_text_are_not_statements():
    assert _rights_statements(
        "-- GRANT nothing\n/* REVOKE\nall */ UPDATE public.trips SET notes = 'GRANT it', purpose = 'it''s -- REVOKE';\n"
        "ALTER TABLE public.trips ADD COLUMN owner text, ADD COLUMN granted boolean;") == []


def test_every_exception_names_a_registered_table():
    tables = set(roles.TABLES)
    assert set(roles.TABLES.values()) == set(roles.CLASS_RIGHTS)
    assert set(roles.SERVICE_ROW_SECURITY) == set(roles.tables_of("service"))
    assert {table for _, table in roles.TABLE_RIGHTS} <= tables
    assert {table for _, table, _ in roles.COLUMN_RIGHTS} <= tables
    for table in roles.EXTRA_POLICIES:
        assert roles.table_entry(table).policies is not None


def test_the_runtime_role_has_nothing_on_service_and_control_tables():
    for table in roles.tables_of("service", "control"):
        entry = roles.table_entry(table)
        assert entry.rights[RUNTIME_ROLE] == frozenset(), table
        assert not [key for key in entry.columns if key[0] == RUNTIME_ROLE], table
    entry = roles.table_entry("ingest_credentials")
    assert "SELECT" not in entry.rights[RUNTIME_ROLE]
    assert "secret_hash" not in entry.columns[RUNTIME_ROLE, "SELECT"]


def test_a_new_account_table_needs_only_its_class(monkeypatch):
    monkeypatch.setitem(roles.TABLES, "probe", "owned")
    entry = roles.table_entry("probe")
    assert entry.rights == {
        RUNTIME_ROLE: {"SELECT", "INSERT", "UPDATE", "DELETE"}, BOOTSTRAP_ROLE: {"SELECT", "DELETE"},
        CONTROL_ROLE: frozenset()}
    assert set(entry.policies) == {"account_isolation", "migration_writer", "bootstrap_defaults"}
    assert entry.columns == {}


def test_a_service_table_must_say_what_row_security_it_has(monkeypatch):
    monkeypatch.setitem(roles.TABLES, "probe", "service")
    with pytest.raises(KeyError, match="probe"):
        roles.table_entry("probe")


def test_each_function_has_one_known_owner_and_caller():
    for signature, function in roles.FUNCTIONS.items():
        assert {function.owner, function.caller} <= ROLES, signature
        assert signature.startswith("public."), signature


def test_the_check_before_migrating_uses_the_entry_from_before_a_pending_change(monkeypatch):
    first, second = roles.table_entry("accounts"), roles.table_entry("places")
    monkeypatch.setattr(roles, "EARLIER_ENTRIES", ((101, "trips", first), (105, "trips", second)))
    assert roles.entries_before({101, 105})["trips"] == first
    assert roles.entries_before({105})["trips"] == second
    assert roles.entries_before({110})["trips"] == roles.table_entry("trips")
