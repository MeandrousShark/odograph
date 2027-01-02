"""Hourly check that the role contract still holds while the app runs."""
from __future__ import annotations

import asyncio
import logging

from app import process_retention
from app.account_context import CONTROL_ROLE, RUNTIME_ROLE, RuntimePrivilegeError
from app.application_roles import ContractMismatch, validate_restricted_connection
from app.worker import RUN_SKIPPED, PokeSweepWorker

log = logging.getLogger(__name__)

CHECK_INTERVAL_S = 3600
# When the check of one role stops, waiting for its connection included. Below
# the 5 s a request waits for a pooled connection. Giving the connection back can
# take longer if the server does not answer the cancel request.
CHECK_TIMEOUT_S = 3
MISMATCH = "database role contract mismatch"


class ContractCheckWorker(PokeSweepWorker):
    """Repeats the startup validation as each restricted role.

    A confirmed mismatch ends the process, so the next start refuses with the
    cause. Any other failure, such as a database that is down or a check that
    runs out of time, is logged and tried again at the next check: an app that
    exits then is not restarted by every supervisor.

    It takes the pools under the capacity lanes, not through one. A runtime
    lane needs an account, and the identity lane serves sign-in and /healthz.
    """

    def __init__(self, pools, state):
        super().__init__(
            task_name="role-contract-check",
            log=log,
            failure_message="role contract check could not run; it is tried again in an hour",
            debounce_s=1,
            sweep_s=CHECK_INTERVAL_S,
        )
        self.pools = pools
        self.state = state
        # The pools were validated when they opened, just before the first run.
        self._validated = True

    async def run_once(self):
        if self._validated:
            self._validated = False
            return RUN_SKIPPED
        try:
            await self._check()
        except (ContractMismatch, RuntimePrivilegeError):
            # Each statement sees the catalogs at its own moment, so a change
            # that commits during the check can look like a mismatch once.
            try:
                await self._check()
            except (ContractMismatch, RuntimePrivilegeError) as exc:
                # First, since a log call can block on a stuck stream.
                process_retention.end_process(MISMATCH)
                log.critical("role contract check failed: %s", exc)

    async def _check(self) -> None:
        for role, pool in ((CONTROL_ROLE, self.pools.control), (RUNTIME_ROLE, self.pools.runtime)):
            async with asyncio.timeout(CHECK_TIMEOUT_S):
                async with pool.connection() as conn:
                    async with conn.transaction():
                        # The server stops a statement even if the cancel request is lost.
                        await conn.execute(
                            "SELECT set_config('statement_timeout', %s, true)", (f"{CHECK_TIMEOUT_S}s",))
                        await validate_restricted_connection(conn, self.state, role)
