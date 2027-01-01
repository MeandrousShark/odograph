"""Draining security mail ends when every task is already finished.

A drain that never yields cannot be timed out from its own event loop, so it
runs in a subprocess with a time limit.
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.ops

REPO_ROOT = Path(__file__).resolve().parents[1]

DRAIN = """
import asyncio
from app.password_reset import SecurityMailAdmission

async def sent():
    return True

async def main():
    admission = SecurityMailAdmission(limit=1)
    await admission._slots.acquire()
    task = asyncio.create_task(sent())
    admission._tasks.add(task)
    task.add_done_callback(admission._finished)
    # The task finishes in this turn; its callback waits for the next one.
    await asyncio.sleep(0)
    assert task.done() and admission._tasks == {task}
    print("draining", flush=True)
    await admission.drain()
    assert not admission._tasks and not admission._slots.locked()
    print("drained", flush=True)

asyncio.run(main())
"""


def test_drain_returns_when_every_task_is_finished_and_no_callback_has_run():
    result = subprocess.run(
        [sys.executable, "-c", DRAIN], cwd=REPO_ROOT, capture_output=True, text=True, timeout=20,
    )
    assert (result.returncode, result.stdout) == (0, "draining\ndrained\n"), result.stderr
