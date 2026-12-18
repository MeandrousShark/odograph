"""The application pools check a connection at checkout without losing a cancel."""
from __future__ import annotations

import asyncio
import os

import pytest
from psycopg.conninfo import make_conninfo
from psycopg_pool import AsyncConnectionPool

from app.account_context import control_connection
from app.application_roles import application_role_pools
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


def test_a_cancel_during_the_checkout_check_reaches_the_caller(monkeypatch):
    """psycopg-pool before 3.3.2 retried the checkout and dropped the cancel."""
    real_check = AsyncConnectionPool.check_connection
    state = {"calls": 0, "started": None}

    async def slow_check(conn):
        state["calls"] += 1
        if state["calls"] == 1:
            state["started"].set()
            await asyncio.sleep(30)
        await real_check(conn)

    # The pools read the check when they are built.
    monkeypatch.setattr(AsyncConnectionPool, "check_connection", staticmethod(slow_check))

    async def scenario():
        owner = make_pool(TEST_DB)
        await owner.open(wait=True)
        try:
            await reset_db(owner)
            async with application_role_pools(TEST_DB) as pools:
                for pool in (pools.control, pools.runtime):
                    state["calls"], state["started"] = 0, asyncio.Event()

                    async def borrow():
                        async with pool.connection() as conn:
                            await conn.execute("SELECT 1")

                    task = asyncio.create_task(borrow())
                    await asyncio.wait_for(state["started"].wait(), 5)
                    task.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await asyncio.wait_for(task, 5)
                    assert state["calls"] == 1
        finally:
            await owner.close()

    asyncio.run(scenario())


def test_replacement_connections_run_with_jit_off():
    async def scenario():
        # An explicit startup option, which the session setting must override.
        url = make_conninfo(TEST_DB, options="-c jit=on")
        owner = make_pool(TEST_DB)
        await owner.open(wait=True)
        try:
            await reset_db(owner)
            async with application_role_pools(url) as pools:
                for pool in (pools.control, pools.runtime):
                    async with pool.connection() as conn:
                        cur = await conn.execute("SELECT pg_backend_pid(), current_setting('jit')")
                        pid, jit = await cur.fetchone()
                    assert jit == "off"
                    async with owner.connection() as conn:
                        cur = await conn.execute("SELECT pg_terminate_backend(%s, 5000)", (pid,))
                        assert (await cur.fetchone())[0] is True
                    async with pool.connection() as conn:
                        cur = await conn.execute("SELECT pg_backend_pid(), current_setting('jit')")
                        replacement, jit = await cur.fetchone()
                    assert replacement != pid
                    assert jit == "off"
        finally:
            await owner.close()

    asyncio.run(scenario())
