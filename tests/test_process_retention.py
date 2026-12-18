"""A retained lease ends the process after a grace, and every park uses one helper."""
from __future__ import annotations

import ast
import asyncio
import logging
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from psycopg import InterfaceError, OperationalError
from psycopg.errors import AdminShutdown

import app.account_work as account_work
import app.digest_summary as digest_summary
import app.preparation as preparation
from app import process_retention
from app.account_context import AccountPrincipal
from app.capacity import AdmissionManager
from app.preparation import PreparationOperation
from app.preparation_resources import PreparationCleanupUnconfirmed
from app.role_setup import RoleSetupError

pytestmark = pytest.mark.unit

APP = Path(__file__).resolve().parents[1] / "app"
EXTERNAL = "external lease backend cleanup unconfirmed"
REPORT_UNLOCK = "report lease cleanup unconfirmed"
REPORT = "report lease backend cleanup unconfirmed"
RESERVATION = "preparation reservation cleanup unconfirmed"
BACKEND = "preparation backend cleanup unconfirmed"
FILES = "preparation file cleanup unconfirmed"
CLOSE = "prepared file close unconfirmed"
DIGEST = "digest cleanup unconfirmed"


class Parked(BaseException):
    """Stands in for a park that never returns."""


@pytest.fixture
def parks(monkeypatch):
    """Replace the helper in the park modules with one that records and raises."""
    reasons = []

    async def fake(reason):
        reasons.append(reason)
        raise Parked

    for module in (account_work, digest_summary, preparation):
        monkeypatch.setattr(module, "retain_process", fake)
    return reasons


def _release(task):
    """End a task waiting in the real helper, without the exit."""
    task._fut_waiter.set_exception(Parked())


# ---- the helper ----

def test_first_call_logs_once_retains_and_exits_after_the_grace_having_flushed(monkeypatch, caplog):
    events = []
    exited = threading.Event()

    class Recording(logging.Handler):
        def emit(self, record):
            pass

        def flush(self):
            events.append("flush")

    def exit_function(status):
        events.append(("exit", status, time.monotonic()))
        exited.set()

    monkeypatch.setattr(process_retention, "_exit", exit_function)
    monkeypatch.setattr(process_retention, "GRACE_S", 0.2)
    handler = Recording()
    logging.getLogger().addHandler(handler)

    async def scenario():
        started = time.monotonic()
        first = asyncio.create_task(process_retention.retain_process("first reason"))
        second = asyncio.create_task(process_retention.retain_process("second reason"))
        await asyncio.sleep(0.01)
        assert process_retention.retained()
        timer = process_retention._timer
        assert timer is not None and timer.daemon and timer.is_alive()
        for _ in range(3):
            first.cancel()
            second.cancel()
            await asyncio.sleep(0)
        await asyncio.sleep(0.01)
        assert not first.done() and not second.done()
        assert not exited.is_set()
        async with asyncio.timeout(5):
            while not exited.is_set():
                await asyncio.sleep(0.01)
        assert process_retention._timer is timer
        assert not first.done() and not second.done()
        for task in (first, second):
            _release(task)
            with pytest.raises(Parked):
                await task
        return started

    caplog.set_level(logging.CRITICAL, logger="app.process_retention")
    try:
        started = asyncio.run(scenario())
        time.sleep(0.3)
    finally:
        logging.getLogger().removeHandler(handler)

    records = [r for r in caplog.records if r.name == "app.process_retention"]
    assert len(records) == 1 and records[0].levelno == logging.CRITICAL
    assert "first reason" in records[0].getMessage()
    assert "second reason" not in caplog.text
    exits = [event for event in events if event != "flush"]
    assert len(exits) == 1
    _, status, at = exits[0]
    assert status == process_retention.EXIT_STATUS != 0
    assert at - started >= 0.2
    assert events.index("flush") < events.index(exits[0])


def test_exit_fires_while_the_event_loop_is_blocked(monkeypatch):
    exited = threading.Event()
    monkeypatch.setattr(process_retention, "_exit", lambda status: exited.set())
    monkeypatch.setattr(process_retention, "GRACE_S", 0.05)

    async def scenario():
        task = asyncio.create_task(process_retention.retain_process("blocked loop"))
        await asyncio.sleep(0)
        # Nothing on the loop runs during this wait.
        assert exited.wait(5)
        await asyncio.sleep(0)
        _release(task)
        with pytest.raises(Parked):
            await task

    asyncio.run(scenario())


def test_a_blocked_log_flush_does_not_hold_the_exit(monkeypatch):
    unblock, exited = threading.Event(), threading.Event()

    class Stuck(logging.Handler):
        def emit(self, record):
            pass

        def flush(self):
            unblock.wait(10)

    monkeypatch.setattr(process_retention, "_exit", lambda status: exited.set())
    monkeypatch.setattr(process_retention, "GRACE_S", 0.01)
    monkeypatch.setattr(process_retention, "FLUSH_S", 0.05)
    handler = Stuck()
    logging.getLogger().addHandler(handler)
    try:
        process_retention._begin("stuck log")
        assert exited.wait(5)
    finally:
        unblock.set()
        logging.getLogger().removeHandler(handler)


def test_reset_cancels_the_timer(monkeypatch):
    exits = []
    monkeypatch.setattr(process_retention, "_exit", exits.append)
    monkeypatch.setattr(process_retention, "GRACE_S", 0.05)
    process_retention._begin("reset")
    process_retention._reset()
    time.sleep(0.15)
    assert exits == [] and not process_retention.retained()


def _awaits_bare_future(node):
    return (isinstance(node, ast.Await) and isinstance(node.value, ast.Call)
            and ast.unparse(node.value.func) == "asyncio.Future" and not node.value.args)


def _swallows_cancellation(handler):
    return ("CancelledError" in ast.unparse(handler.type or ast.Constant(None))
            and len(handler.body) == 1 and isinstance(handler.body[0], ast.Continue))


@pytest.mark.parametrize("name", ["account_work.py", "preparation.py", "digest_summary.py"])
def test_no_park_loop_remains_outside_the_helper(name):
    tree = ast.parse((APP / name).read_text())
    assert not [node for node in ast.walk(tree) if _awaits_bare_future(node)]
    for loop in (node for node in ast.walk(tree) if isinstance(node, ast.While)):
        handlers = [h for node in ast.walk(loop) if isinstance(node, ast.Try) for h in node.handlers]
        assert not any(_swallows_cancellation(h) for h in handlers), name
    assert "retain_process" in (APP / name).read_text()


# ---- app/account_work.py ----

def _lease_connection(monkeypatch, phase=None, error=None):
    class Cursor:
        async def fetchone(self):
            return (True,)

    class Connection:
        @asynccontextmanager
        async def transaction(self):
            yield

        async def execute(self, query, *args):
            kind = "setup" if query.startswith("SET") else "unlock" if "unlock" in query else "acquire"
            if kind == phase:
                raise error
            return Cursor()

    @asynccontextmanager
    async def connection(pool):
        yield Connection()

    monkeypatch.setattr(account_work, "_lease_connection", connection)


@pytest.mark.parametrize("phase,error,body,parked", [
    ("setup", OperationalError("lost"), None, True),
    ("acquire", InterfaceError("lost"), None, True),
    (None, None, OperationalError("lost on another connection"), True),
    ("acquire", AdminShutdown("stopped"), None, False),
    (None, None, ValueError("body"), False),
])
def test_external_account_work_parks_on_an_error_with_no_sqlstate(monkeypatch, parks, phase, error, body, parked):
    _lease_connection(monkeypatch, phase, error)

    async def scenario():
        async with account_work.external_account_work(SimpleNamespace(), 7):
            if body is not None:
                raise body

    expected = Parked if parked else type(error or body)
    with pytest.raises(expected):
        asyncio.run(scenario())
    assert parks == ([EXTERNAL] if parked else [])


@pytest.mark.parametrize("error", [
    OperationalError("lost"), AdminShutdown("stopped"), ValueError("other"), asyncio.CancelledError(),
])
def test_report_unlock_parks_on_any_failure(monkeypatch, parks, error):
    _lease_connection(monkeypatch, "unlock", error)

    async def scenario():
        async with account_work.report_account_work(SimpleNamespace(), AccountPrincipal(7, True, 1)):
            pass

    with pytest.raises(Parked):
        asyncio.run(scenario())
    assert parks == [REPORT_UNLOCK]


@pytest.mark.parametrize("phase,error,body,parked", [
    ("setup", OperationalError("lost"), None, True),
    ("acquire", InterfaceError("lost"), None, True),
    (None, None, OperationalError("lost on another connection"), True),
    ("setup", AdminShutdown("stopped"), None, False),
    (None, None, ValueError("body"), False),
])
def test_report_account_work_parks_on_an_error_with_no_sqlstate(monkeypatch, parks, phase, error, body, parked):
    _lease_connection(monkeypatch, phase, error)

    async def scenario():
        async with account_work.report_account_work(SimpleNamespace(), AccountPrincipal(7, True, 1)):
            if body is not None:
                raise body

    expected = Parked if parked else type(error or body)
    with pytest.raises(expected):
        asyncio.run(scenario())
    assert parks == ([REPORT] if parked else [])


class _SetupConnection:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


@pytest.mark.parametrize("work", [
    lambda: account_work.external_account_work(SimpleNamespace(conninfo="x"), 7),
    lambda: account_work.report_account_work(SimpleNamespace(conninfo="x"), AccountPrincipal(7, True, 1)),
], ids=["external", "report"])
def test_a_lost_connection_while_setting_up_the_lease_does_not_park(monkeypatch, parks, work):
    class Safe:
        @classmethod
        async def connect(cls, *args, **kwargs):
            return _SetupConnection()

    async def lost(conn):
        raise OperationalError("lost")

    monkeypatch.setattr(account_work, "_SafeConnection", Safe)
    monkeypatch.setattr(account_work, "disable_session_jit", lost)

    async def scenario():
        async with work():
            pytest.fail("the lease body must not run")

    with pytest.raises(RoleSetupError, match="^database connection failed$"):
        asyncio.run(scenario())
    assert parks == []


# ---- app/preparation.py ----

async def _owned(function):
    async with AdmissionManager().operation("foreground", AccountPrincipal(1, True, 1)):
        return await function()


class _UnconfirmedReservation:
    def release(self):
        pass


def test_unconfirmed_reservation_parks(tmp_path, monkeypatch, parks):
    def acquire(*args):
        raise PreparationCleanupUnconfirmed(_UnconfirmedReservation())

    monkeypatch.setattr("app.preparation.SpoolReservation.acquire", acquire)

    async def run():
        async with PreparationOperation(spool_root=tmp_path / "spool"):
            pytest.fail("entered without a reservation")

    with pytest.raises(Parked):
        asyncio.run(_owned(run))
    assert parks == [RESERVATION]


def test_unconfirmed_reservation_after_cancellation_parks(tmp_path, monkeypatch, parks):
    began, release = threading.Event(), threading.Event()

    def acquire(*args):
        began.set()
        release.wait(3)
        raise PreparationCleanupUnconfirmed(_UnconfirmedReservation())

    monkeypatch.setattr("app.preparation.SpoolReservation.acquire", acquire)

    async def run():
        async def enter():
            async with PreparationOperation(spool_root=tmp_path / "spool"):
                pass

        task = asyncio.create_task(enter())
        while not began.is_set():
            await asyncio.sleep(0.001)
        task.cancel()
        await asyncio.sleep(0.01)
        assert parks == []
        release.set()
        with pytest.raises(Parked):
            await task

    asyncio.run(_owned(run))
    assert parks == [RESERVATION]


@pytest.mark.parametrize("error,parked", [
    (OperationalError("lost"), True), (InterfaceError("lost"), True),
    (AdminShutdown("stopped"), False), (ValueError("other"), False),
])
def test_operation_exit_parks_on_an_error_with_no_sqlstate(tmp_path, parks, error, parked):
    async def run():
        operation = PreparationOperation(spool_root=tmp_path / "spool")
        try:
            async with operation:
                raise error
        finally:
            await operation.close()

    with pytest.raises(Parked if parked else type(error)):
        asyncio.run(_owned(run))
    assert parks == ([BACKEND] if parked else [])


@pytest.mark.parametrize("error,parked", [
    (OperationalError("lost"), True), (InterfaceError("lost"), True),
    (AdminShutdown("stopped"), False), (ValueError("other"), False),
])
def test_backend_failure_parks_on_an_error_with_no_sqlstate(tmp_path, parks, error, parked):
    async def run():
        async with PreparationOperation(spool_root=tmp_path / "spool") as op:
            if parked:
                with pytest.raises(Parked):
                    await op.backend_failure(error)
            else:
                assert await op.backend_failure(error) is None

    asyncio.run(_owned(run))
    assert parks == ([BACKEND] if parked else [])


@pytest.mark.parametrize("error,parked", [
    (OperationalError("lost"), True), (InterfaceError("lost"), True),
    (AdminShutdown("stopped"), False), (ValueError("other"), False),
])
def test_performed_work_parks_on_an_error_with_no_sqlstate(tmp_path, parks, error, parked):
    async def work():
        raise error

    async def run():
        async with PreparationOperation(spool_root=tmp_path / "spool") as op:
            with pytest.raises(Parked if parked else type(error)):
                await op.perform(work)

    asyncio.run(_owned(run))
    assert parks == ([BACKEND] if parked else [])


def test_unconfirmed_file_cleanup_parks(tmp_path, parks):
    async def run():
        op = PreparationOperation(spool_root=tmp_path / "spool")
        with pytest.raises(Parked):
            async with op:
                real = op.reservation.release

                def release():
                    real()
                    raise OSError("cleanup unconfirmed")

                op.reservation.release = release
        op.budget.close()

    asyncio.run(_owned(run))
    assert parks == [FILES]


def test_unconfirmed_response_file_close_parks(tmp_path, parks):
    async def run():
        async with PreparationOperation(spool_root=tmp_path / "spool") as op:
            with op.budget.open("result") as output:
                output.write(b"x")
            await op.finish_preparation()
            response = op.prepared("result", media_type="text/plain")
            real_open = op.budget.open

            class Stream:
                def __init__(self, stream):
                    self.stream = stream

                def read(self, size):
                    return self.stream.read(size)

                def close(self):
                    self.stream.close()
                    raise OSError("close unconfirmed")

            op.budget.open = lambda name, mode: Stream(real_open(name, mode))

            async def send(message):
                pass

            with pytest.raises(Parked):
                await response({}, None, send)
            assert parks == [CLOSE]

    asyncio.run(_owned(run))
    assert parks == [CLOSE]


# ---- app/digest_summary.py ----

@pytest.mark.parametrize("started,error,parked", [
    (True, OperationalError("lost"), True), (True, InterfaceError("lost"), True),
    (False, OperationalError("lost"), False), (True, AdminShutdown("stopped"), False),
])
def test_digest_turn_parks_on_an_error_with_no_sqlstate_after_preparation(parks, started, error, parked):
    async def turn(control):
        control.preparation_started = started
        raise error

    with pytest.raises(Parked if parked else type(error)):
        asyncio.run(digest_summary.owned_digest_turn(turn))
    assert parks == ([DIGEST] if parked else [])


async def _parks(reason):
    task = asyncio.create_task(process_retention.retain_process(reason))
    for _ in range(3):
        await asyncio.sleep(0)
        task.cancel()
    await asyncio.sleep(0.01)
    assert not task.done()
    assert process_retention.retained()
    _release(task)
    with pytest.raises(Parked):
        await task


def test_a_raising_log_handler_does_not_unwind_the_caller(monkeypatch):
    class Raising(logging.Handler):
        def handle(self, record):
            raise RuntimeError("log handler failed")

    monkeypatch.setattr(process_retention, "GRACE_S", 60)
    handler = Raising()
    logging.getLogger("app.process_retention").addHandler(handler)
    try:
        asyncio.run(_parks("raising handler"))
    finally:
        logging.getLogger("app.process_retention").removeHandler(handler)
    assert process_retention._timer is not None


def test_a_timer_that_cannot_start_still_parks(monkeypatch, caplog):
    def fail(self):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(process_retention.threading.Timer, "start", fail)
    caplog.set_level(logging.CRITICAL, logger="app.process_retention")
    asyncio.run(_parks("no timer"))
    assert process_retention._timer is None
    assert "did not start" in caplog.text
