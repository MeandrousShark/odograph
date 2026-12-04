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
#                 time (run_migrations below).
#   901409        ROLE_SETUP_ADVISORY_LOCK_KEY: application role setup and
#                 contract checks (app/role_setup.py, app/application_roles.py).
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


class SchemaTooNewError(RuntimeError):
    """The database was migrated by a newer release than this image."""

    def __init__(self, stored: int, newest: int):
        self.stored = stored
        self.newest = newest
        super().__init__(
            f"database schema version {stored} is newer than this image's newest "
            f"migration {newest}, so a newer release migrated it. Run the newer "
            "release that migrated this database, or restore the verified "
            "pre-upgrade backup under this image (see docs/upgrading.md, Rollback)"
        )


def _migration_version(path: pathlib.Path) -> int:
    return int(path.name.split("_", 1)[0])


def newest_migration_version(paths) -> int:
    return max((_migration_version(path) for path in paths), default=0)


def check_schema_ceiling(stored: int, newest: int | None = None) -> None:
    """Raise SchemaTooNewError if `stored` is above the newest shipped migration."""
    if newest is None:
        newest = newest_migration_version(MIGRATIONS_DIR.glob("*.sql"))
    if stored > newest:
        raise SchemaTooNewError(stored, newest)


async def _fetch_schema_version(conn) -> int:
    cur = await conn.execute("SELECT COALESCE(max(version), 0) FROM schema_migrations")
    row = await cur.fetchone()
    return row[0]


async def run_migrations(pool: AsyncConnectionPool, config=None) -> None:
    paths = sorted(MIGRATIONS_DIR.glob("*.sql"))
    for path in paths:
        if not MIGRATION_FILENAME_RE.match(path.name):
            raise ValueError(
                f"migration filename {path.name!r} does not start with a "
                "numeric NNN_ prefix"
            )
    newest = newest_migration_version(paths)

    async with pool.connection() as conn:
        await check_migration_role(conn)
        # Transaction-scoped, not session-scoped `pg_advisory_lock`: it
        # releases automatically on commit *or* rollback, so a migration
        # that fails mid-loop can never leave the lock held and wedge every
        # later process's startup (same reasoning as app/detector/runner.py's
        # detector lock docstring). Blocking, not try-lock, because two
        # app processes starting simultaneously must both come up correctly:
        # the second blocks here until the first's transaction commits, then
        # finds every migration already recorded in schema_migrations below
        # and applies none, rather than racing the version check and
        # double-applying one.
        await conn.execute(
            "SELECT pg_advisory_xact_lock(%s)", (RUN_MIGRATIONS_ADVISORY_LOCK_KEY,)
        )
        await conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations ("
            " version int PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())"
        )
        cur = await conn.execute("SELECT version FROM schema_migrations")
        applied = {row[0] for row in await cur.fetchall()}
        # Refuse before applying anything: an older image cannot know what a
        # newer release's migrations changed.
        check_schema_ceiling(max(applied, default=0), newest)
        for path in paths:
            version = _migration_version(path)
            if version in applied:
                continue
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
