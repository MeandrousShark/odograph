"""The application pools replace a connection the server ended while it was idle."""
from __future__ import annotations

import asyncio
import os

import pytest

from app.account_context import control_connection
from app.application_roles import application_role_pools, prepare_application_roles
from app.db import make_pool
from conftest import reset_db

TEST_DB = os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not TEST_DB, reason="requires disposable PostGIS")


async def _backend_pid(pool):
    async with pool.connection() as conn:
        cur = await conn.execute("SELECT pg_backend_pid()")
        return (await cur.fetchone())[0]


def test_terminated_idle_connections_are_replaced_at_the_next_checkout():
    async def scenario():
        owner = make_pool(TEST_DB)
        await owner.open(wait=True)
        try:
            await reset_db(owner)
            async with owner.connection() as conn:
                await conn.execute("DROP SCHEMA IF EXISTS odograph_service CASCADE")
            await prepare_application_roles(TEST_DB)
            async with application_role_pools(TEST_DB) as pools:
                for pool in (pools.control, pools.runtime):
                    # Each pool holds one idle connection, so the next checkout reuses it.
                    assert pool.get_stats()["pool_size"] == 1
                    pid = await _backend_pid(pool)
                    async with owner.connection() as conn:
                        cur = await conn.execute("SELECT pg_terminate_backend(%s, 5000)", (pid,))
                        assert (await cur.fetchone())[0] is True
                    if pool is pools.control:
                        async with control_connection(pool) as conn:
                            cur = await conn.execute("SELECT pg_backend_pid()")
                            replacement = (await cur.fetchone())[0]
                    else:
                        replacement = await _backend_pid(pool)
                    assert replacement != pid
        finally:
            await owner.close()

    asyncio.run(scenario())
