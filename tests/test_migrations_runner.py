"""Non-DB tests for app.db.run_migrations's filename validation.

Validation runs before any pool connection is opened, so this can be
exercised without a real database: a `FakePool` whose `.connection()` would
raise if ever called proves nothing was applied.
"""
from __future__ import annotations

import asyncio

import pytest

from app.db import (
    DETECTOR_ACCOUNT_LOCK_CLASS_ID,
    DETECTOR_ADVISORY_LOCK_KEY,
    EMAIL_DIGEST_ADVISORY_LOCK_KEY,
    EMPTY_DATABASE_SQL,
    INVITATION_EMAIL_LOCK_CLASS_ID,
    NUDGE_ADVISORY_LOCK_KEY,
    ODOMETER_REMINDER_ADVISORY_LOCK_KEY,
    MIGRATIONS_DIR,
    RUN_MIGRATIONS_ADVISORY_LOCK_KEY,
    SCHEMA_FLOOR,
    SchemaDamagedError,
    SchemaRefusedError,
    SchemaTooNewError,
    SchemaTooOldError,
    SchemaUnversionedError,
    check_database_schema,
    check_ledger,
    known_migrations,
    newest_migration_version,
    run_migrations,
)


class FakePool:
    def connection(self):
        raise AssertionError("run_migrations touched the pool before validating filenames")


def test_advisory_lock_registry_preserves_every_deployed_key():
    assert DETECTOR_ADVISORY_LOCK_KEY == 0x6D696C6531
    assert NUDGE_ADVISORY_LOCK_KEY == 901405
    assert ODOMETER_REMINDER_ADVISORY_LOCK_KEY == 901406
    assert EMAIL_DIGEST_ADVISORY_LOCK_KEY == 901407
    assert RUN_MIGRATIONS_ADVISORY_LOCK_KEY == 901408
    assert len({
        DETECTOR_ADVISORY_LOCK_KEY,
        NUDGE_ADVISORY_LOCK_KEY,
        ODOMETER_REMINDER_ADVISORY_LOCK_KEY,
        EMAIL_DIGEST_ADVISORY_LOCK_KEY,
        RUN_MIGRATIONS_ADVISORY_LOCK_KEY,
    }) == 5


def test_two_int_advisory_lock_classes_are_distinct():
    # 901411 and 901412 are taken in scripts/sql (OIDC attempts, lifecycle).
    assert INVITATION_EMAIL_LOCK_CLASS_ID == 901410
    assert DETECTOR_ACCOUNT_LOCK_CLASS_ID == 901413


def test_bad_migration_filename_rejected_before_applying_anything(tmp_path, monkeypatch):
    (tmp_path / "001_ok.sql").write_text("SELECT 1;")
    (tmp_path / "not_numbered.sql").write_text("SELECT 1;")

    import app.db as db_module

    monkeypatch.setattr(db_module, "MIGRATIONS_DIR", tmp_path)

    with pytest.raises(ValueError, match="not_numbered.sql"):
        asyncio.run(run_migrations(FakePool()))
    with pytest.raises(ValueError, match="not_numbered.sql"):
        known_migrations()


def test_newest_migration_version_is_the_highest_number_not_the_last_name(tmp_path):
    for name in ("001_a.sql", "010_b.sql", "002_c.sql", "9_d.sql"):
        (tmp_path / name).write_text("SELECT 1;")

    assert newest_migration_version(sorted(tmp_path.glob("*.sql"))) == 10
    assert newest_migration_version([]) == 0


def test_newest_migration_version_matches_the_shipped_migrations():
    paths = sorted(MIGRATIONS_DIR.glob("*.sql"))
    assert newest_migration_version(paths) == max(int(p.name.split("_", 1)[0]) for p in paths)


def test_schema_too_new_message_names_both_versions_and_the_recovery():
    error = SchemaTooNewError(45, 44)

    assert (error.stored, error.newest) == (45, 44)
    assert str(error) == (
        "database schema version 45 is newer than this image's newest migration 44, "
        "so a newer release migrated it. Run the newer release that migrated this "
        "database, or restore the verified pre-upgrade backup under this image "
        "(see docs/upgrading.md, Rollback)"
    )


TO_52 = set(range(1, 53))


def test_the_policy_starts_at_52_and_knows_the_shipped_migrations():
    assert SCHEMA_FLOOR == 52
    assert known_migrations() == {int(p.name.split("_", 1)[0]) for p in MIGRATIONS_DIR.glob("*.sql")}
    assert TO_52 <= known_migrations()


@pytest.mark.parametrize("applied,known", [
    (TO_52, TO_52),
    (TO_52, TO_52 | {53, 100}),
    (TO_52 | {100}, TO_52 | {53, 100}),
    (TO_52 | {53, 100}, TO_52 | {53, 100}),
], ids=["floor", "pending", "later-known-first", "all"])
def test_a_ledger_with_the_whole_floor_and_known_migrations_is_supported(applied, known):
    check_ledger(applied, known)


@pytest.mark.parametrize("applied,known,error,attributes", [
    (set(), TO_52, SchemaUnversionedError, {}),
    (TO_52 | {53}, TO_52, SchemaTooNewError, {"stored": 53, "newest": 52}),
    (TO_52 | {53, 100}, TO_52 | {100}, SchemaTooNewError, {"stored": 53, "newest": 100}),
    ({1, 2, 60}, TO_52, SchemaTooNewError, {"stored": 60, "newest": 52}),
    (TO_52 | {0}, TO_52, SchemaTooNewError, {"stored": 0, "newest": 52}),
    ({1}, TO_52, SchemaTooOldError, {"stored": 1}),
    (set(range(1, 52)), TO_52 | {100}, SchemaTooOldError, {"stored": 51}),
    (set(range(1, 52)) | {100}, TO_52 | {100}, SchemaDamagedError, {"missing": 52}),
    (TO_52 - {1}, TO_52, SchemaDamagedError, {"missing": 1}),
    (set(range(1, 41)) - {30}, TO_52, SchemaDamagedError, {"missing": 30}),
], ids=["empty-ledger", "newer", "unknown-below-known", "unknown-and-gaps", "zero", "oldest",
        "one-below-floor", "gap-at-floor", "gap-at-start", "gap-below-floor"])
def test_every_other_ledger_is_refused_for_its_own_reason(applied, known, error, attributes):
    with pytest.raises(SchemaRefusedError) as failure:
        check_ledger(applied, known)
    assert type(failure.value) is error
    assert {name: getattr(failure.value, name) for name in attributes} == attributes


def test_each_refusal_has_its_own_status_and_advice():
    errors = [SchemaUnversionedError(), SchemaTooNewError(53, 100), SchemaTooOldError(51), SchemaDamagedError(52)]
    assert [error.status for error in errors] == ["unversioned", "unknown_migration", "too_old", "damaged"]
    advice = ["is not a versioned Odograph database", "Use a newer release that knows it",
              "Upgrade to the latest 1.x release first",
              "Restore the last good backup, and do not start any release on this database"]
    for error, text in zip(errors, advice):
        assert text in str(error)


class _LedgerConnection:
    """Answers the ledger's existence, its rows and whether the database is empty."""

    def __init__(self, ledger, empty):
        self.ledger, self.empty = ledger, empty

    async def execute(self, statement):
        assert statement.startswith("SELECT")
        if "to_regclass" in statement:
            self.answer = [(self.ledger is not None,)]
        elif "pg_depend" in statement:
            self.answer = [(self.empty,)]
        else:
            self.answer = [(version,) for version in self.ledger]
        return self

    async def fetchone(self):
        return self.answer[0]

    async def fetchall(self):
        return self.answer


def test_only_a_database_with_nothing_in_it_may_lack_a_ledger():
    asyncio.run(check_database_schema(_LedgerConnection(None, empty=True)))
    asyncio.run(check_database_schema(_LedgerConnection(sorted(known_migrations()), empty=False)))
    for ledger in (None, []):
        with pytest.raises(SchemaUnversionedError):
            asyncio.run(check_database_schema(_LedgerConnection(ledger, empty=False)))


def test_the_app_and_the_restore_script_share_one_definition_of_empty():
    script = (MIGRATIONS_DIR.parent / "scripts" / "restore_database.sh").read_text()
    condition = EMPTY_DATABASE_SQL.split("FROM pg_class c", 1)[1].removesuffix(")")
    assert condition in script
