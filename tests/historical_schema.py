"""Databases older than the app supports, for tests of historical migrations.

The app refuses to migrate or start a database below its schema floor. These
helpers apply the same plain steps under the same locks, without that check,
so a test can build an older schema with its roles and upgrade it. Use the
app's own functions for any schema it supports.
"""
from __future__ import annotations

from contextlib import asynccontextmanager

from app.application_roles import apply_application_roles, open_role_pools, role_setup_connection
from app.db import apply_migrations, migration_connection, migration_paths


async def run_historical_migrations(pool, config=None) -> None:
    paths = migration_paths()
    async with migration_connection(pool) as conn:
        await apply_migrations(conn, paths, config)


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
