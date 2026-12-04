"""/healthz reads process state before it borrows a connection."""
from __future__ import annotations

import asyncio
import logging
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest

from app import main, process_retention
from app.main import create_app
from app.worker import PokeSweepWorker
from tests.auth_db_fixtures import auth_config

pytestmark = pytest.mark.unit


class NoBorrowPool:
    def connection(self, **kwargs):
        raise AssertionError("process state must answer before borrowing")


class SelectPool:
    def __init__(self):
        self.queries = []

    @asynccontextmanager
    async def connection(self, **kwargs):
        pool = self

        class Cursor:
            async def fetchone(self):
                return (None,)

        class Connection:
            async def execute(self, query, *args):
                pool.queries.append(query)
                return Cursor()

        yield Connection()


class Exited(BaseException):
    pass


class _Worker(PokeSweepWorker):
    def __init__(self, error=None):
        super().__init__(task_name="test-worker", log=logging.getLogger("test-worker"),
                         failure_message="failed", debounce_s=0, sweep_s=3600)
        self.error = error

    async def run_once(self):
        if self.error is not None:
            raise self.error


def _app(pool):
    app = create_app(auth_config("postgresql://unused"))
    app.state.control_pool = pool
    return app


async def _get(app):
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        return await client.get("/healthz")


def test_no_workers_on_state_is_healthy():
    pool = SelectPool()
    response = asyncio.run(_get(_app(pool)))
    assert response.status_code == 200 and response.json() == {"ok": True}
    assert "SELECT 1" in pool.queries


def test_running_workers_are_healthy():
    async def scenario():
        pool = SelectPool()
        app = _app(pool)
        worker = _Worker()
        app.state.snap_worker = worker
        await worker.start()
        try:
            await asyncio.sleep(0.01)
            response = await _get(app)
        finally:
            await worker.stop()
        assert response.status_code == 200 and response.json() == {"ok": True}
        assert "SELECT 1" in pool.queries

    asyncio.run(scenario())


def test_retained_process_is_unhealthy_without_a_connection():
    process_retention._begin("test retention")
    response = asyncio.run(_get(_app(NoBorrowPool())))
    assert response.status_code == 503 and response.json() == {"ok": False}


def test_exited_worker_task_is_unhealthy_without_a_connection():
    async def scenario():
        app = _app(NoBorrowPool())
        worker = _Worker(Exited())
        app.state.geocode_worker = worker
        await worker.start()
        await asyncio.sleep(0.01)
        assert worker.task_exited
        return await _get(app)

    response = asyncio.run(scenario())
    assert response.status_code == 503 and response.json() == {"ok": False}


def _started(status, monotonic_age_s, wall_age=None):
    """Start a run monotonic_age_s ago, with a wall-clock start wall_age ago."""
    status.run_started_monotonic = time.monotonic() - monotonic_age_s
    age = timedelta(seconds=monotonic_age_s) if wall_age is None else wall_age
    status.run_started_at = datetime.now(timezone.utc) - age


STALE_S = main.STALE_RUN.total_seconds()


def test_stale_run_is_unhealthy_without_a_connection():
    app = _app(NoBorrowPool())
    worker = _Worker()
    _started(worker.status, STALE_S + 1)
    app.state.detector_scheduler = worker
    response = asyncio.run(_get(app))
    assert response.status_code == 503 and response.json() == {"ok": False}


def test_run_within_the_threshold_is_healthy():
    pool = SelectPool()
    app = _app(pool)
    worker = _Worker()
    _started(worker.status, STALE_S - 60)
    app.state.detector_scheduler = worker
    response = asyncio.run(_get(app))
    assert response.status_code == 200 and response.json() == {"ok": True}


def test_a_wall_clock_jump_alone_does_not_make_a_run_stale():
    app = _app(SelectPool())
    worker = _Worker()
    _started(worker.status, 1, wall_age=main.STALE_RUN + timedelta(hours=1))
    app.state.detector_scheduler = worker
    response = asyncio.run(_get(app))
    assert response.status_code == 200 and response.json() == {"ok": True}


def test_wall_clock_start_is_used_without_a_monotonic_one():
    app = _app(NoBorrowPool())
    worker = _Worker()
    worker.status.run_started_at = datetime.now(timezone.utc) - main.STALE_RUN - timedelta(seconds=1)
    app.state.detector_scheduler = worker
    response = asyncio.run(_get(app))
    assert response.status_code == 503 and response.json() == {"ok": False}


def test_disabled_and_cleanly_stopped_workers_are_healthy():
    async def scenario():
        app = _app(SelectPool())
        app.state.snap_worker = None
        stopped = _Worker()
        app.state.geocode_worker = stopped
        app.state.retention_worker = SimpleNamespace(task_exited=False, status=None)
        await stopped.start()
        await asyncio.sleep(0.01)
        await stopped.stop()
        assert not stopped.task_exited
        return await _get(app)

    response = asyncio.run(scenario())
    assert response.status_code == 200 and response.json() == {"ok": True}


def test_reason_is_logged_once_on_change_and_once_on_clear(caplog):
    caplog.set_level(logging.INFO, logger="app.main")
    app = _app(SelectPool())
    worker = _Worker()
    app.state.retention_worker = worker

    async def scenario():
        _started(worker.status, STALE_S + 1)
        unhealthy = [await _get(app) for _ in range(3)]
        worker.status.finish_run()
        healthy = [await _get(app) for _ in range(3)]
        return unhealthy, healthy

    unhealthy, healthy = asyncio.run(scenario())
    assert [r.status_code for r in unhealthy] == [503] * 3
    assert [r.status_code for r in healthy] == [200] * 3
    messages = [r.getMessage() for r in caplog.records if r.name == "app.main" and "healthz" in r.getMessage()]
    assert len(messages) == 2
    assert "unhealthy" in messages[0] and "retention worker run in progress" in messages[0]
    assert "healthy again" in messages[1]
    assert all(r.json().keys() == {"ok"} for r in unhealthy)
