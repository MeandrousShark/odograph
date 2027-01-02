"""End the process when it can no longer be trusted to serve.

That is when a lease release cannot be confirmed, or when the database no
longer holds the role contract (app/contract_check.py).

A closed client cannot confirm that the server ended its transaction or
released its advisory lock, so purge exclusion stays unknown until the
process ends and every connection closes. The task that saw the fault keeps
its admission and lease by never returning, and the process exits after a
short grace so its supervisor can start it again.
"""
from __future__ import annotations

import asyncio
import logging
import os
import sys
import threading
from typing import NoReturn

GRACE_S = 10.0
EXIT_STATUS = 1
# Bounds the log flush so a blocked log stream cannot hold the exit.
FLUSH_S = 2.0

log = logging.getLogger(__name__)

_lock = threading.Lock()
UNCONFIRMED_CLEANUP = "process retained after an unconfirmed lease cleanup"

_reason: str | None = None
_health_reason: str | None = None
_timer: threading.Timer | None = None
# Replaced in tests; the timer keeps the function it started with.
_exit = os._exit


def retained() -> bool:
    return _reason is not None


def health_reason() -> str | None:
    """Why /healthz reports the process unhealthy, or None."""
    return _health_reason


def end_process(reason: str) -> None:
    """End the process after the grace, with `reason` in the log and /healthz."""
    _begin(reason, reason)


async def retain_process(reason: str) -> NoReturn:
    """Never return, and end the process after the grace.

    Cancellation is swallowed: the caller's admission and lease must stay
    held until the process ends.
    """
    _begin(reason)
    while True:
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            continue


def _begin(reason: str, health_reason: str = UNCONFIRMED_CLEANUP) -> None:
    """Never raises: the caller must still reach the park."""
    global _reason, _health_reason, _timer
    with _lock:
        if _reason is not None:
            return
        _reason, _health_reason = reason, health_reason
        started = False
        # A thread, not the event loop: the loop may be blocked, closed, or
        # stuck in a shutdown that waits on the retained tasks. It starts
        # before the log call, which could block on a stuck stream.
        try:
            timer = threading.Timer(GRACE_S, _end, args=(_exit,))
            timer.daemon = True
            timer.start()
            _timer, started = timer, True
        except Exception:
            # The process stays retained without an exit and waits for its
            # supervisor or operator to end it.
            _timer = None
    try:
        if not started:
            log.critical("%s; the exit timer did not start, so the process stays retained "
                         "until it is restarted", reason)
        else:
            log.critical("%s; exiting in %g s so the database connections close", reason, GRACE_S)
    except Exception:
        pass


def _flush_logs() -> None:
    loggers = [logging.getLogger()] + [
        item for item in list(logging.Logger.manager.loggerDict.values())
        if isinstance(item, logging.Logger)]
    for logger in loggers:
        for handler in list(logger.handlers):
            try:
                handler.flush()
            except Exception:
                pass
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except Exception:
            pass


def _end(exit_function) -> None:
    try:
        flusher = threading.Thread(target=_flush_logs, daemon=True)
        flusher.start()
        flusher.join(FLUSH_S)
    finally:
        exit_function(EXIT_STATUS)


def _reset() -> None:
    """Test support: cancel the timer and forget the retained state."""
    global _reason, _health_reason, _timer
    with _lock:
        if _timer is not None:
            _timer.cancel()
        _reason = _health_reason = _timer = None
