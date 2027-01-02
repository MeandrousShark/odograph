from __future__ import annotations

import logging
import pathlib
import re

from psycopg_pool import AsyncConnectionPool

log = logging.getLogger(__name__)

MIGRATIONS_DIR = pathlib.Path(__file__).resolve().parent.parent / "migrations"

MIGRATION_FILENAME_RE = re.compile(r"^\d+_")

# Advisory-lock registry: every key in use. PostgreSQL keeps the single-bigint
# and two-int (class, key) namespaces apart. Keys are taken by
# pg_advisory_xact_lock unless noted. Add any new key here.
#
# Single-bigint keys:
#   0x6D696C6531  DETECTOR_ADVISORY_LOCK_KEY: held shared by detector, import
#                 and structural trip mutations, blocking or as a try-lock
#                 (app/detector/lock.py);
#                 exclusive holders (an older process during upgrade,
#                 scripts/sql/cleanup_test_device.sql) exclude every account.
#   0x6D696C6537  TRACKING_PROVISION_LOCK_KEY: tracking device, alias and
#                 credential changes (app/tracking.py,
#                 scripts/sql/cleanup_test_device.sql).
#   901405        NUDGE_ADVISORY_LOCK_KEY: weekly nudge run and its prepared
#                 delivery (app/nudge.py, app/ntfy_preparation.py).
#   901406        ODOMETER_REMINDER_ADVISORY_LOCK_KEY: odometer reminder run and
#                 its prepared delivery (app/odometer_reminder.py,
#                 app/ntfy_preparation.py).
#   901407        EMAIL_DIGEST_ADVISORY_LOCK_KEY: email digest runs
#                 (app/email_digest.py).
#   901408        RUN_MIGRATIONS_ADVISORY_LOCK_KEY: one migration runner at a
#                 time (lock_migrations below). Setup takes it before 901409.
#   901409        ROLE_SETUP_ADVISORY_LOCK_KEY: application role setup and
#                 contract checks (app/application_roles.py).
#   -account_id   Per-account work lease, always negative so it cannot meet a
#                 positive key. Held shared by external and report account work
#                 (app/account_work.py: transaction-scoped, and session-scoped
#                 with an explicit unlock for reports). Account purge takes it
#                 exclusive with a try-lock and refuses while one is held
#                 (scripts/sql/account_lifecycle.sql).
#
# Two-int keys (class, key); a hash collision only serializes unrelated work:
#   901410, hashtext(email)       INVITATION_EMAIL_LOCK_CLASS_ID: one
#                                 invitation operation per target email
#                                 (scripts/sql/member_invitations.sql).
#   901411, 1                     OIDC attempts and action proofs: start and
#                                 reauth finish (scripts/sql/oidc_attempts.sql).
#   901411, hashtext(admin id)    member invitation issue and resend, per
#                                 inviting admin
#                                 (scripts/sql/member_invitations.sql).
#   901412, 1                     account lifecycle: enable and disable,
#                                 deletion request and cancel, purge
#                                 (scripts/sql/account_lifecycle.sql).
#   901413, 1                     mobile authorization request cap check
#                                 (migrations/049_mobile_authorization.sql).
#   901413, hashtext(account id)  DETECTOR_ACCOUNT_LOCK_CLASS_ID: per-account
#                                 detector exclusion, blocking or as a
#                                 try-lock (app/detector/lock.py).
DETECTOR_ADVISORY_LOCK_KEY = 0x6D696C6531  # "mile1"
TRACKING_PROVISION_LOCK_KEY = 0x6D696C6537
NUDGE_ADVISORY_LOCK_KEY = 901405
ODOMETER_REMINDER_ADVISORY_LOCK_KEY = 901406
EMAIL_DIGEST_ADVISORY_LOCK_KEY = 901407
RUN_MIGRATIONS_ADVISORY_LOCK_KEY = 901408
ROLE_SETUP_ADVISORY_LOCK_KEY = 901409
INVITATION_EMAIL_LOCK_CLASS_ID = 901410
DETECTOR_ACCOUNT_LOCK_CLASS_ID = 901413


def make_pool(database_url: str) -> AsyncConnectionPool:
    # max_size 6: up to 3 concurrent borrowers now (detector run, snap
    # worker run, an in-flight UI request), each potentially wanting more
    # than one connection briefly.
    return AsyncConnectionPool(database_url, min_size=1, max_size=6, open=False)


class MigrationRoleError(RuntimeError):
    """The migration role cannot migrate and manage Odograph's roles."""


async def check_migration_role(conn) -> None:
    """Refuse a migration role that is not a superuser.

    Owned tables force their account policies even on their owner, so a data
    migration run by a plain owner role would silently touch no rows. Role
    setup also strips SUPERUSER and BYPASSRLS from Odograph's roles, which
    only a superuser may do, so BYPASSRLS alone would fail after migrating.
    """
    cur = await conn.execute(
        "SELECT rolsuper FROM pg_roles WHERE rolname = current_user"
    )
    row = await cur.fetchone()
    if row is None or not row[0]:
        raise MigrationRoleError(
            "database migrations require a DATABASE_URL role that is a superuser, "
            "to migrate under forced row-level security and manage Odograph's "
            "roles; the configured role is not a superuser"
        )


# The oldest schema this release upgrades. Every migration up to it must be
# recorded, so an older install goes through the latest 1.x release first.
SCHEMA_FLOOR = 52
# 1.x releases only have migrations below this number.
FIRST_2_0_MIGRATION = 100

# Whether a database holds no relation of its own. An extension's relations do
# not count, since a fresh database image may already have PostGIS installed.
# scripts/restore_database.sh asks the same of a restore target.
EMPTY_DATABASE_SQL = (
    "SELECT NOT EXISTS (SELECT 1 "
    "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
    "WHERE n.nspname NOT IN ('pg_catalog','information_schema') "
    "AND c.relkind IN ('r','p','v','m','S','f') "
    "AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.classid = 'pg_class'::regclass "
    "AND d.objid = c.oid AND d.deptype = 'e'))"
)


class SchemaRefusedError(RuntimeError):
    """This release does not support the database's schema.

    Messages name only schema versions, so every caller may print them.
    """

    status: str


class SchemaUnversionedError(SchemaRefusedError):
    """The database holds something, but no record of Odograph migrations."""

    status = "unversioned"

    def __init__(self):
        super().__init__(
            "the database is not empty and has no record of applied migrations, so it "
            "is not a versioned Odograph database. Use an empty database for a new "
            "install, or restore a backup into one (see docs/backups.md)"
        )


class SchemaTooNewError(SchemaRefusedError):
    """The database holds a migration this release does not know."""

    status = "unknown_migration"

    def __init__(self, stored: int, newest: int):
        self.stored = stored
        self.newest = newest
        if stored > newest:
            message = (
                f"database schema version {stored} is newer than this image's newest "
                f"migration {newest}, so a newer release migrated it. Run the newer "
                "release that migrated this database, or restore the verified "
                "pre-upgrade backup under this image (see docs/upgrading.md, Rollback)"
            )
        else:
            message = (
                f"the database has migration {stored}, which this image does not know, "
                f"although its newest is {newest}, so a release this one does not know "
                "migrated it. Use a newer release that knows it, or restore the verified "
                "pre-upgrade backup under this image (see docs/upgrading.md, Rollback)"
            )
        super().__init__(message)


class SchemaTooOldError(SchemaRefusedError):
    """The database stops below the oldest schema this release upgrades."""

    status = "too_old"

    def __init__(self, stored: int):
        self.stored = stored
        super().__init__(
            f"database schema version {stored} is older than {SCHEMA_FLOOR}, the oldest "
            "this release can upgrade. Upgrade to the latest 1.x release first, then to "
            "this one (see docs/upgrading.md)"
        )


class SchemaDamagedError(SchemaRefusedError):
    """The database's record of migrations has a gap."""

    status = "damaged"

    def __init__(self, missing: int):
        self.missing = missing
        super().__init__(
            f"the database's record of applied migrations is damaged: migration {missing} "
            "is missing although a later one is recorded. Restore the last good backup, "
            "and do not start any release on this database (see docs/backups.md)"
        )


class SchemaPendingError(SchemaRefusedError):
    """A command met a database that this release has yet to migrate."""

    status = "behind"

    def __init__(self, missing: int):
        self.missing = missing
        super().__init__(
            f"the database does not have migration {missing} yet, which this release applies "
            "when the app starts. Start the app once, then run this command again"
        )


def _migration_version(path: pathlib.Path) -> int:
    return int(path.name.split("_", 1)[0])


def migration_paths() -> list[pathlib.Path]:
    paths = sorted(MIGRATIONS_DIR.glob("*.sql"))
    for path in paths:
        if not MIGRATION_FILENAME_RE.match(path.name):
            raise ValueError(
                f"migration filename {path.name!r} does not start with a "
                "numeric NNN_ prefix"
            )
    by_version: dict[int, pathlib.Path] = {}
    for path in paths:
        # The ledger has one row per number, so the second would be skipped.
        other = by_version.setdefault(_migration_version(path), path)
        if other is not path:
            raise ValueError(f"migrations {other.name!r} and {path.name!r} have the same number")
    return paths


def newest_migration_version(paths) -> int:
    return max((_migration_version(path) for path in paths), default=0)


def known_migrations() -> frozenset[int]:
    """Every migration this release knows. scripts/restore_database.sh reads
    this and SCHEMA_FLOOR from the installed image."""
    return frozenset(_migration_version(path) for path in migration_paths())


def check_ledger(applied, known=None) -> None:
    """Raise the SchemaRefusedError that fits a database with these applied
    migrations. A database that is empty has no ledger to check."""
    applied = set(applied)
    known = known_migrations() if known is None else set(known)
    if not applied:
        raise SchemaUnversionedError()
    unknown = applied - known
    if unknown:
        raise SchemaTooNewError(max(unknown), max(known, default=0))
    missing = set(range(1, SCHEMA_FLOOR + 1)) - applied
    if not missing:
        return
    if min(missing) > max(applied):
        raise SchemaTooOldError(max(applied))
    raise SchemaDamagedError(min(missing))


async def _fetch_schema_version(conn) -> int:
    cur = await conn.execute("SELECT COALESCE(max(version), 0) FROM schema_migrations")
    row = await cur.fetchone()
    return row[0]


async def read_ledger(conn) -> set[int] | None:
    """The applied migrations, or None when the database is empty.

    A schema_migrations table that is not Odograph's, such as one with text
    versions, counts as no record at all.
    """
    # Emptiness first: a first start or a restore commits its tables and its
    # ledger together, so a database seen as not empty already has its ledger.
    # The other order can miss the ledger and then find the tables.
    cur = await conn.execute(EMPTY_DATABASE_SQL)
    empty = (await cur.fetchone())[0]
    cur = await conn.execute(
        "SELECT EXISTS (SELECT 1 FROM pg_attribute WHERE attname = 'version' AND NOT attisdropped "
        "AND attrelid = to_regclass('public.schema_migrations'))"
    )
    if not (await cur.fetchone())[0]:
        return None if empty else set()
    cur = await conn.execute("SELECT version FROM public.schema_migrations")
    versions = {row[0] for row in await cur.fetchall()}
    return versions if all(type(version) is int for version in versions) else set()


async def check_database_schema(conn) -> None:
    """Refuse a database this release does not support, changing nothing."""
    applied = await read_ledger(conn)
    if applied is not None:
        check_ledger(applied)


async def lock_migrations(conn) -> None:
    """Let this transaction migrate, alone among all processes."""
    await check_migration_role(conn)
    # Transaction-scoped, not session-scoped `pg_advisory_lock`: it
    # releases automatically on commit *or* rollback, so a migration
    # that fails mid-loop can never leave the lock held and wedge every
    # later process's startup (same reasoning as app/detector/runner.py's
    # detector lock docstring). Blocking, not try-lock, because two
    # app processes starting simultaneously must both come up correctly:
    # the second blocks here until the first's transaction commits, then
    # finds every migration already recorded in schema_migrations
    # and applies none, rather than racing the version check and
    # double-applying one.
    await conn.execute(
        "SELECT pg_advisory_xact_lock(%s)", (RUN_MIGRATIONS_ADVISORY_LOCK_KEY,)
    )


async def _create_ledger(conn) -> None:
    await conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations ("
        " version int PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())"
    )


async def unapplied_migrations(conn) -> dict[int, pathlib.Path]:
    """{version: path} of every known migration the database lacks, in order."""
    cur = await conn.execute("SELECT version FROM public.schema_migrations")
    applied = {row[0] for row in await cur.fetchall()}
    return {version: path for path in migration_paths()
            if (version := _migration_version(path)) not in applied}


async def pending_migrations(conn) -> dict[int, pathlib.Path]:
    """The migrations to apply now, in a transaction that holds the lock.

    Refuses a database this release does not support. An empty one gets its
    ledger here.
    """
    await check_database_schema(conn)
    # A restore run by hand does not take the migration lock, so it may have
    # committed tables since that check. Check again before migrating a ledger.
    await _create_ledger(conn)
    cur = await conn.execute("SELECT EXISTS (SELECT 1 FROM schema_migrations)")
    if (await cur.fetchone())[0]:
        check_ledger(await read_ledger(conn))
    return await unapplied_migrations(conn)


async def apply_migrations(conn, paths, config=None) -> None:
    """Apply each migration and record it. The role contract comes after, in
    the same transaction (app/application_roles.py, setup_database)."""
    for path in paths:
        version = _migration_version(path)
        log.info("applying migration %s", path.name)
        if version == 26:
            from app.ownership import preflight_ownership
            await preflight_ownership(conn)
        await conn.execute(path.read_text())
        if version == 26:
            from app.ownership import import_legacy_configuration
            await import_legacy_configuration(conn, config)
        await conn.execute(
            "INSERT INTO schema_migrations (version) VALUES (%s)", (version,)
        )
