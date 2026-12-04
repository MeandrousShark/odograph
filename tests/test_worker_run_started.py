"""Both guarded runs record the start of a run in progress and clear it after."""
from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace

import pytest

from app.account_workers import AccountWorker
from app.capacity import AdmissionManager
from app.worker import RUN_SKIPPED, PokeSweepWorker, TurnOutcome

pytestmark = pytest.mark.unit

OUTCOMES = ["success", "skip", "failure"]


class _Loop(PokeSweepWorker):
    def __init__(self, outcome):
        super().__init__(task_name="test-loop", log=logging.getLogger("test-loop"),
                         failure_message="failed", debounce_s=0, sweep_s=3600)
        self.outcome = outcome
        self.seen = None

    async def run_once(self):
        self.seen = self.status.run_started_at
        self.seen_monotonic = self.status.run_started_monotonic
        if self.outcome == "failure":
            raise ValueError("failed")
        return RUN_SKIPPED if self.outcome == "skip" else None


def _account_worker(outcome):
    worker = AccountWorker(SimpleNamespace(runtime=None, control=None), None, lambda pool, config: None,
                           label="test-account", debounce_s=0, sweep_s=3600, capacity=AdmissionManager())
    worker.seen = None

    async def run_turn():
        worker.seen = worker.status.run_started_at
        worker.seen_monotonic = worker.status.run_started_monotonic
        if outcome == "failure":
            raise ValueError("failed")
        return TurnOutcome(skipped=outcome == "skip")

    worker.run_turn = run_turn
    return worker


@pytest.mark.parametrize("build", [_Loop, _account_worker], ids=["loop", "account"])
@pytest.mark.parametrize("outcome", OUTCOMES)
def test_guarded_run_sets_and_clears_the_start_time(build, outcome):
    worker = build(outcome)
    assert worker.status.run_started_at is None
    asyncio.run(worker._run_guarded())
    assert worker.seen is not None and worker.seen == worker.status.last_run_at
    assert worker.seen_monotonic is not None
    assert worker.status.run_started_at is None and worker.status.run_started_monotonic is None
    recorded = {"success": worker.status.last_success_at, "skip": worker.status.last_skip_at,
                "failure": worker.status.last_failure_at}
    assert recorded[outcome] is not None
    assert [name for name, value in recorded.items() if value is not None] == [outcome]


@pytest.mark.parametrize("build", [_Loop, _account_worker], ids=["loop", "account"])
def test_cancelled_run_clears_the_start_time(build):
    worker = build("success")
    started = asyncio.Event()

    async def hang(*args):
        started.set()
        await asyncio.Event().wait()

    if isinstance(worker, AccountWorker):
        worker.run_turn = hang
    else:
        worker.run_once = hang

    async def scenario():
        task = asyncio.create_task(worker._run_guarded())
        await started.wait()
        assert worker.status.run_started_at is not None
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    assert worker.status.run_started_at is None and worker.status.run_started_monotonic is None
