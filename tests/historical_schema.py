"""Databases older than the app supports, for tests of historical migrations.

The app refuses to migrate or start a database below its schema floor. These
helpers apply the migrations under the same lock without that check, and the
roles as the 1.x releases did, so a test can build an older schema with its
roles and upgrade it. Use the app's own functions for any schema it supports.
"""
from __future__ import annotations

from contextlib import asynccontextmanager

from app.db import SCHEMA_FLOOR, _create_ledger, apply_migrations, lock_migrations, unapplied_migrations
from tests.contract_1x import apply_application_roles, open_role_pools, role_setup_connection


async def run_historical_migrations(pool, config=None) -> None:
    """Migrate up to the app's schema floor, the last schema of the 1.x releases."""
    async with pool.connection() as conn:
        await lock_migrations(conn)
        await _create_ledger(conn)
        pending = await unapplied_migrations(conn)
        await apply_migrations(
            conn, [path for version, path in pending.items() if version <= SCHEMA_FLOOR], config)


async def prepare_historical_roles(database_url, *, restoring=False, storage_config=None):
    async with role_setup_connection(database_url) as conn:
        return await apply_application_roles(conn, restoring=restoring, storage_config=storage_config)


@asynccontextmanager
async def historical_role_pools(database_url):
    async with open_role_pools(database_url, await prepare_historical_roles(database_url)) as pools:
        yield pools


async def finalize_historical_restore(database_url) -> None:
    await prepare_historical_roles(database_url, restoring=True)
    async with historical_role_pools(database_url):
        pass
