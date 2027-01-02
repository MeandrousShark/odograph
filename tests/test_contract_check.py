"""The hourly role contract check: what ends the process and what only waits."""
from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from types import SimpleNamespace

import httpx
import pytest
from psycopg import OperationalError
from psycopg_pool import PoolTimeout

import app.contract_check as contract_check
from app import process_retention
from app.account_context import CONTROL_ROLE, RUNTIME_ROLE, RuntimePrivilegeError
from app.application_roles import ContractMismatch
from app.main import create_app
from app.role_setup import RoleSetupError
from app.worker import RUN_SKIPPED
from tests.auth_db_fixtures import auth_config

pytestmark = pytest.mark.unit
BOTH = [CONTROL_ROLE, RUNTIME_ROLE]


class _Connection:
    async def execute(self, *args):
        pass

    @asynccontextmanager
    async def transaction(self):
        yield


class _Pool:
    @asynccontextmanager
    async def connection(self):
        yield _Connection()


@pytest.fixture
def check(monkeypatch):
    """Runs the worker's check against a list of answers, one per validation."""
    ended, asked = [], []
    monkeypatch.setattr(process_retention, "end_process", ended.append)

    def run(*answers):
        remaining = list(answers)
        asked.clear()

        async def validate(conn, state, role):
            asked.append(role)
            answer = remaining.pop(0) if remaining else None
            if answer is not None:
                raise answer

        monkeypatch.setattr(contract_check, "validate_restricted_connection", validate)

        async def scenario():
            worker = contract_check.ContractCheckWorker(SimpleNamespace(control=_Pool(), runtime=_Pool()), None)
            assert await worker.run_once() is RUN_SKIPPED and asked == []
            await worker.run_once()
        try:
            asyncio.run(scenario())
        finally:
            run.asked = list(asked)
        return ended
    return run


def test_a_contract_that_holds_is_checked_as_both_roles(check):
    assert check() == []
    assert check.asked == BOTH


@pytest.mark.parametrize("error", [ContractMismatch("drift"), RuntimePrivilegeError("can bypass")])
def test_a_confirmed_mismatch_ends_the_process(check, caplog, error):
    assert check(error, error) == [contract_check.MISMATCH]
    assert str(error) in caplog.text


def test_a_mismatch_that_is_gone_on_the_second_look_does_not(check):
    assert check(ContractMismatch("drift")) == []
    assert check.asked == [CONTROL_ROLE, *BOTH]


@pytest.mark.parametrize("error", [
    OperationalError("down"), PoolTimeout("busy"), RoleSetupError("database connection failed"), TimeoutError()])
@pytest.mark.parametrize("before", [(), (ContractMismatch("drift"),)], ids=["first", "while-confirming"])
def test_any_other_failure_is_left_to_the_worker_to_log_and_retry(check, error, before):
    with pytest.raises(type(error)):
        check(*before, error)
    assert process_retention.health_reason() is None


def test_the_exit_is_armed_before_the_mismatch_is_logged(check, monkeypatch):
    def stuck(*args):
        raise OSError("stream is gone")

    monkeypatch.setattr(contract_check.log, "critical", stuck)
    ended = []
    monkeypatch.setattr(process_retention, "end_process", ended.append)
    with pytest.raises(OSError):
        check(ContractMismatch("drift"), ContractMismatch("drift"))
    assert ended == [contract_check.MISMATCH]


@pytest.mark.parametrize("stuck", ["checkout", "validation", "confirmation"])
def test_running_out_of_time_is_not_a_mismatch(monkeypatch, stuck):
    ended, asked = [], []
    monkeypatch.setattr(process_retention, "end_process", ended.append)
    monkeypatch.setattr(contract_check, "CHECK_TIMEOUT_S", 0.05)

    class _Busy(_Pool):
        @asynccontextmanager
        async def connection(self):
            await asyncio.sleep(30)
            yield _Connection()

    async def validate(conn, state, role):
        asked.append(role)
        if stuck == "confirmation" and len(asked) == 1:
            raise ContractMismatch("drift")
        await asyncio.sleep(30)

    monkeypatch.setattr(contract_check, "validate_restricted_connection", validate)

    async def scenario():
        control = _Busy() if stuck == "checkout" else _Pool()
        worker = contract_check.ContractCheckWorker(SimpleNamespace(control=control, runtime=_Pool()), None)
        await worker.run_once()
        async with asyncio.timeout(5):
            await worker.run_once()

    with pytest.raises(TimeoutError):
        asyncio.run(scenario())
    assert ended == [] and len(asked) == {"checkout": 0, "validation": 1, "confirmation": 2}[stuck]


def test_the_worker_survives_a_failed_check(monkeypatch, caplog):
    async def down(conn, state, role):
        raise OperationalError("down")

    monkeypatch.setattr(contract_check, "validate_restricted_connection", down)

    async def scenario():
        worker = contract_check.ContractCheckWorker(SimpleNamespace(control=_Pool(), runtime=_Pool()), None)
        assert worker.sweep_s == 3600
        worker.debounce_s = 0
        await worker.start()
        try:
            await asyncio.sleep(0.01)
            worker.poke()
            await asyncio.sleep(0.05)
            assert not worker.task_exited
        finally:
            await worker.stop()

    asyncio.run(scenario())
    assert "role contract check could not run" in caplog.text


def test_healthz_names_the_mismatch_in_the_log(caplog):
    caplog.set_level(logging.INFO, logger="app.main")
    app = create_app(auth_config("postgresql://unused"))
    process_retention.end_process(contract_check.MISMATCH)

    async def get():
        async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
            return await client.get("/healthz")

    response = asyncio.run(get())
    assert response.status_code == 503 and response.json() == {"ok": False}
    assert contract_check.MISMATCH in caplog.text and "lease" not in caplog.text


def test_healthz_is_unhealthy_once_the_check_itself_has_stopped():
    app = create_app(auth_config("postgresql://unused"))
    app.state.contract_check_worker = SimpleNamespace(task_exited=True, status=None)

    async def get():
        async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
            return await client.get("/healthz")

    assert asyncio.run(get()).status_code == 503
