"""scripts/restore_database.sh against a real PostgreSQL.

A stand-in for Compose passes every database command to a task-owned
container, so the real script, pg_restore and server decide what a failed
load leaves behind. The app image's role commands and schema policy run from
this checkout; an older image's answers are canned.
"""
from __future__ import annotations

import asyncio
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest
from fastapi import Depends, FastAPI, Request
from starlette.responses import Response

from app.accounts import create_admin, get_account
from app.api_grants import authenticate_access_token, create_grant, refresh_grant
from app.api_v1 import WebSessionMiddleware
from app.application_roles import application_role_pools, prepare_application_roles
from app.auth import AuthRedirect, require_user
from app.db import MIGRATIONS_DIR, make_pool
from tests.auth_db_fixtures import auth_config
from tests.historical_schema import prepare_historical_roles, run_historical_migrations


REPO_ROOT = Path(__file__).resolve().parents[1]
TEST_DB_SCRIPT = REPO_ROOT / "scripts" / "test_db.sh"
RESTORE_SCRIPT = REPO_ROOT / "scripts" / "restore_database.sh"
POINTS = 60_000
COMPLETE = f"{POINTS}|{POINTS}|52|1"

SHIM = r"""#!/usr/bin/env bash
set -u
case "$1" in
    ps) printf 'project-db-1|running|db|db\n' ;;
    run)
        case "$*" in
            *odograph-schema-policy*)
                if [ -n "${OLDER_IMAGE:-}" ]; then echo "odograph-schema-policy none end"; exit 0; fi
                cd "$APP_ROOT" && exec "$APP_PYTHON" -c "${!#}"
                ;;
            *odograph-newest-migration*) echo "odograph-newest-migration $IMAGE_VERSION" ;;
            *"python -m app.application_roles finalize-restore")
                if [ -n "${PAUSE_FINALIZE:-}" ]; then : > "$PAUSE_FINALIZE"; exec sleep 45; fi
                cd "$APP_ROOT" && exec "$APP_PYTHON" -c "$APP_ROLES" "${!#}"
                ;;
            *"python -m app.application_roles "*) cd "$APP_ROOT" && exec "$APP_PYTHON" -c "$APP_ROLES" "${!#}" ;;
            *) exit 1 ;;
        esac
        ;;
    exec)
        shift 3
        case "$*" in
            *odograph-signed-out*)
                if [ -n "${OLDER_SCRIPT:-}" ]; then echo odograph-signed-out; exit 0; fi
                ;;
            *--single-transaction*)
                if [ -n "${PAUSE_AT:-}" ]; then
                    { head -c "$PAUSE_AT"; : > "$PAUSED"; until [ -e "$PAUSED.over" ]; do sleep 0.1; done; cat; } |
                        sh -c 'echo $$ > "$PAUSED.client"; exec podman exec -i "$CONTAINER" "$@"' sh "$@"
                    exit "${PIPESTATUS[1]}"
                fi
                ;;
        esac
        if [ -n "${DROP_IF_INPUT_LEFT:-}" ] && [[ "$*" == *pg_restore* ]]; then
            exec podman exec -i "$CONTAINER" sh -c '
                output="$(mktemp)"
                "$@" > "$output"
                status=$?
                [ "$(head -c 1 | wc -c)" -ne 0 ] || cat "$output"
                cat > /dev/null
                rm "$output"
                exit "$status"
            ' sh "$@"
        fi
        exec podman exec -i "$CONTAINER" "$@"
        ;;
    *) exit 1 ;;
esac
"""


# The image's own command. A release before the random part added only the
# minimum, which a spread of one reproduces.
APP_ROLES = """
import os, pathlib
import app.application_roles as roles
import app.db as db
db.MIGRATIONS_DIR = pathlib.Path(os.environ.get("IMAGE_MIGRATIONS", db.MIGRATIONS_DIR))
roles.RESTORE_AUTH_VERSION_SPREAD = int(os.environ.get("VERSION_SPREAD", roles.RESTORE_AUTH_VERSION_SPREAD))
roles.main()
"""


def _podman(*args: str, stdin: bytes | None = None) -> bytes:
    result = subprocess.run(["podman", *args], input=stdin, capture_output=True, timeout=50)
    assert result.returncode == 0, result.stderr.decode(errors="replace")
    return result.stdout


class _Database:
    def __init__(self, container: str, url: str):
        self.container = container
        self.url = url

    def sql(self, statement: str, dbname: str = "mileage") -> str:
        return _podman(
            "exec", self.container, "psql", "-X", "-q", "-v", "ON_ERROR_STOP=1",
            "-U", "mileage", "-d", dbname, "-Atc", statement,
        ).decode().strip()

    def recreate(self) -> None:
        self.sql("DROP DATABASE IF EXISTS mileage WITH (FORCE)", "postgres")
        self.sql("CREATE DATABASE mileage", "postgres")

    def restart(self) -> None:
        _podman("restart", self.container)
        deadline = time.monotonic() + 30
        while subprocess.run(
            ["podman", "exec", self.container, "pg_isready", "-h", "127.0.0.1", "-U", "mileage"],
            capture_output=True, timeout=20,
        ).returncode != 0:
            assert time.monotonic() < deadline, "the database did not come back"
            time.sleep(0.2)

    def relations(self) -> str:
        return self.sql("SELECT count(*) FROM pg_class WHERE relnamespace = 'public'::regnamespace")

    def contents(self) -> str:
        return self.sql(
            "SELECT (SELECT count(*) FROM points), (SELECT count(*) FROM z_late), "
            "(SELECT max(version) FROM schema_migrations), (SELECT count(*) FROM pg_largeobject_metadata)"
        )

    def load_sessions(self) -> str:
        return self.sql(
            "SELECT count(*) FROM pg_stat_activity WHERE application_name LIKE 'odograph-restore-%'"
        )


@pytest.fixture(scope="module")
def server():
    task_id = f"restore-real-{secrets.token_hex(6)}"
    try:
        started = subprocess.run(
            ["bash", str(TEST_DB_SCRIPT), "start", task_id], capture_output=True, text=True, timeout=55
        )
        assert started.returncode == 0, started.stderr
        container = _podman(
            "ps", "-q", "--filter", f"label=io.odograph.test-db-task={task_id}"
        ).decode().strip()
        [url] = re.findall(r"postgresql://[^']+", started.stdout)
        yield _Database(container, url)
    finally:
        subprocess.run(["bash", str(TEST_DB_SCRIPT), "cleanup", task_id], check=True, timeout=55)


@pytest.fixture(scope="module")
def dump(server) -> bytes:
    # pg_dump writes table data by name, so z_late follows the ledger: a cut
    # inside it passes the version check and fails during the load.
    server.recreate()
    server.sql(
        "CREATE TABLE schema_migrations (version int PRIMARY KEY, applied_at timestamptz DEFAULT now());"
        "INSERT INTO schema_migrations (version) SELECT generate_series(1, 52);"
        "CREATE TABLE points (id int PRIMARY KEY, note text);"
        f"INSERT INTO points SELECT g, md5(g::text) FROM generate_series(1, {POINTS}) g;"
        "CREATE TABLE z_late (id int PRIMARY KEY, note text);"
        f"INSERT INTO z_late SELECT g, md5(g::text) FROM generate_series(1, {POINTS}) g;"
        "SELECT lo_from_bytea(0, 'large object')"
    )
    return _podman("exec", server.container, "pg_dump", "-U", "mileage", "-d", "mileage", "-Fc")


@pytest.fixture
def database(server, dump) -> _Database:
    server.recreate()
    return server


def _command(tmp_path: Path, database: _Database, archive: bytes, **overrides: str):
    (tmp_path / "compose.yaml").write_text("services: {}\n")
    shim = tmp_path / "podman-compose"
    shim.write_text(SHIM)
    shim.chmod(0o755)
    path = tmp_path / "archive.dump"
    path.write_bytes(archive)
    env = {
        **os.environ,
        "COMPOSE_CMD": str(shim),
        "CONTAINER": database.container,
        "IMAGE_VERSION": "52",
        "APP_ROOT": str(REPO_ROOT),
        "APP_PYTHON": sys.executable,
        "APP_ROLES": APP_ROLES,
        "DATABASE_URL": database.url,
        **overrides,
    }
    return ["bash", str(RESTORE_SCRIPT), "--skip-checksum", str(path)], env


def _restore(tmp_path: Path, database: _Database, archive: bytes, **overrides: str):
    command, env = _command(tmp_path, database, archive, **overrides)
    return subprocess.run(command, cwd=tmp_path, env=env, capture_output=True, text=True, timeout=50)


def _wait_for_load(process: subprocess.Popen, ready, problem: str) -> None:
    """Fails with the script's output as soon as it exits before it is ready."""
    deadline = time.monotonic() + 30
    while not ready():
        exited = process.poll() is not None
        if exited or time.monotonic() >= deadline:
            if not exited:
                # SIGTERM lets the script stop the load, which holds its output.
                process.terminate()
            try:
                stdout, stderr = process.communicate(timeout=10)
            except subprocess.TimeoutExpired as error:
                # A command that hangs keeps the pipes open and the signal waiting.
                process.kill()
                process.wait()
                stdout, stderr = ((part or b"").decode() for part in (error.stdout, error.stderr))
            state = f"exited with {process.returncode}" if exited else "was still running after 30 s"
            pytest.fail(f"{problem}: the script {state}\nstdout:\n{stdout}\nstderr:\n{stderr}")
        time.sleep(0.1)


def _assert_empty_then_retry(tmp_path: Path, database: _Database, dump: bytes) -> None:
    assert database.relations() == "0"
    assert database.load_sessions() == "0"
    retry = _restore(tmp_path, database, dump)
    assert retry.returncode == 0, retry.stderr
    assert database.contents() == COMPLETE


def test_complete_archive_restores_everything(tmp_path, database, dump):
    result = _restore(tmp_path, database, dump)

    assert result.returncode == 0, result.stderr
    assert "Restored schema version: 52" in result.stdout
    assert database.contents() == COMPLETE


def test_restore_works_when_output_is_lost_with_input_left_unread(tmp_path, database, dump):
    # Podman does this now and then, and still reports success.
    result = _restore(tmp_path, database, dump, DROP_IF_INPUT_LEFT="1")

    assert result.returncode == 0, result.stderr
    assert database.contents() == COMPLETE


def test_early_load_failure_is_reported_when_output_is_lost_with_input_left_unread(
    tmp_path, database, dump
):
    # Not a relation that makes the target look used, but it stops the first table.
    database.sql("CREATE TYPE points AS (id int)")

    result = _restore(tmp_path, database, dump, DROP_IF_INPUT_LEFT="1")

    assert result.returncode == 1
    assert "nothing was restored" in result.stderr


@pytest.mark.parametrize("missing", ["quarter", "last-byte"])
def test_cut_off_archive_restores_nothing_and_can_be_retried(tmp_path, database, dump, missing):
    cut = dump[: len(dump) * 3 // 4] if missing == "quarter" else dump[:-1]

    result = _restore(tmp_path, database, cut)

    assert result.returncode != 0
    assert "pg_restore: error:" in result.stderr
    assert "nothing was restored" in result.stderr
    _assert_empty_then_retry(tmp_path, database, dump)


def test_newer_archive_is_refused_before_anything_changes(tmp_path, database, dump):
    result = _restore(tmp_path, database, dump, IMAGE_VERSION="51", OLDER_IMAGE="1")

    assert result.returncode != 0
    assert "schema version 52" in result.stderr
    assert database.relations() == "0"


@pytest.mark.parametrize("victim", ["pg_restore", "session", "script", "client"])
def test_interrupted_load_restores_nothing_and_can_be_retried(tmp_path, database, dump, victim):
    paused = tmp_path / "paused"
    command, env = _command(
        tmp_path, database, dump, PAUSE_AT=str(len(dump) * 3 // 4), PAUSED=str(paused)
    )
    process = subprocess.Popen(
        command, cwd=tmp_path, env=env, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE
    )
    try:
        _wait_for_load(
            process,
            lambda: paused.exists() and database.load_sessions() == "1",
            "the load never opened its session",
        )
        if victim == "pg_restore":
            _podman(
                "exec", database.container, "sh", "-c",
                'for p in /proc/[0-9]*; do [ "$(cat "$p/comm" 2>/dev/null)" != pg_restore ] || kill -9 "${p#/proc/}"; done',
            )
        elif victim == "session":
            database.sql(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE application_name LIKE 'odograph-restore-%'"
            )
        elif victim == "client":
            os.kill(int(Path(f"{paused}.client").read_text()), signal.SIGKILL)
        else:
            process.send_signal(signal.SIGTERM)
        if victim != "script":
            Path(f"{paused}.over").touch()
        _, stderr = process.communicate(timeout=45)
    finally:
        if process.poll() is None:
            process.kill()
            process.communicate()

    assert process.returncode == (143 if victim == "script" else 1)
    if victim in ("script", "client"):
        assert "its result is unclear" in stderr
        deadline = time.monotonic() + 15
        while database.load_sessions() != "0" and time.monotonic() < deadline:
            time.sleep(0.1)
    else:
        # Saying so means the script itself waited for the session to end.
        assert "nothing was restored" in stderr
    _assert_empty_then_retry(tmp_path, database, dump)


def test_archive_rewritten_during_the_load_is_reported(tmp_path, database, dump):
    paused = tmp_path / "paused"
    command, env = _command(
        tmp_path, database, dump, PAUSE_AT=str(len(dump) * 3 // 4), PAUSED=str(paused)
    )
    process = subprocess.Popen(
        command, cwd=tmp_path, env=env, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE
    )
    try:
        _wait_for_load(process, paused.exists, "the load never started")
        # As a backup job that writes the same name does. The load keeps the
        # file it opened, so it succeeds.
        (tmp_path / "next.dump").write_bytes(dump)
        (tmp_path / "next.dump").replace(tmp_path / "archive.dump")
        Path(f"{paused}.over").touch()
        stdout, stderr = process.communicate(timeout=45)
    finally:
        if process.poll() is None:
            process.kill()
            process.communicate()

    assert process.returncode == 1
    assert database.contents() == COMPLETE
    assert "changed while it was loading" in stderr
    assert "Restore complete" not in stdout


# ---------------------------------------------------------------------------
# Accounts: a restore ends every session and signed-in app
# ---------------------------------------------------------------------------

MINIMUM_STEP = 1_000_000_000
NEWEST_MIGRATION = str(max(int(path.name.split("_", 1)[0]) for path in MIGRATIONS_DIR.glob("*.sql")))


class _Site:
    """The app's own session and API credential checks on the restored
    database, with one session secret throughout."""

    def __init__(self, url: str):
        self.url = url

    def _app(self, pools) -> FastAPI:
        app = FastAPI()
        app.add_middleware(WebSessionMiddleware, secret_key="unchanged-session-secret", https_only=False)
        app.state.config = auth_config(self.url)
        app.state.control_pool = pools.control
        app.state.runtime_pool = pools.runtime
        app.state.make_detector_runner = lambda pool: None

        @app.exception_handler(AuthRedirect)
        async def refused(request: Request, exc: AuthRedirect):
            return Response(status_code=401)

        @app.post("/sign-in/{account_id}/{version}")
        async def sign_in(request: Request, account_id: int, version: int):
            request.session.update(account_id=account_id, auth_version=version, csrf="csrf")
            return Response(status_code=204)

        @app.get("/page")
        async def page(user: dict = Depends(require_user)):
            return {"id": user["id"]}

        return app

    async def _open(self, callback):
        async with application_role_pools(self.url) as pools:
            transport = httpx.ASGITransport(app=self._app(pools))
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                return await callback(pools, client)

    def sign_in(self, account_ids: list[int]) -> list[tuple[int, dict, object]]:
        """A browser session and an API grant for each account."""
        async def run(pools, client):
            issued = []
            for account_id in account_ids:
                async with pools.control.connection() as conn:
                    version = (await get_account(conn, account_id))["auth_version"]
                    tokens = await create_grant(conn, account_id, version, "Phone")
                assert tokens is not None
                client.cookies.clear()
                assert (await client.post(f"/sign-in/{account_id}/{version}")).status_code == 204
                issued.append((account_id, dict(client.cookies), tokens))
            return issued
        return asyncio.run(self._open(run))

    def works(self, credentials) -> list[tuple[bool, bool]]:
        """Whether each session, and each access token, is accepted."""
        async def run(pools, client):
            answers = []
            for _, cookies, tokens in credentials:
                client.cookies.clear()
                client.cookies.update(cookies)
                status = (await client.get("/page")).status_code
                assert status in (200, 401)
                async with pools.control.connection() as conn:
                    access = await authenticate_access_token(conn, tokens.access_token)
                answers.append((status == 200, access is not None))
            return answers
        return asyncio.run(self._open(run))

    def refreshes(self, credentials) -> list[bool]:
        async def run(pools, client):
            answers = []
            for _, _, tokens in credentials:
                async with pools.control.connection() as conn:
                    answers.append((await refresh_grant(conn, tokens.refresh_token)).tokens is not None)
            return answers
        return asyncio.run(self._open(run))


def _archive(server: _Database, *options: str) -> bytes:
    return _podman("exec", server.container, "pg_dump", "-U", "mileage", "-d", "mileage", "-Fc", *options)


@pytest.fixture(scope="module")
def accounts_dump(server):
    """An archive of the real schema with two signed-in accounts."""
    server.recreate()
    asyncio.run(prepare_application_roles(server.url))
    account_ids = asyncio.run(_seed_accounts(server))
    issued = _Site(server.url).sign_in(account_ids)
    assert _Site(server.url).works(issued) == [(True, True)] * 2
    return _archive(server), account_ids, issued


@pytest.fixture(scope="module")
def older_dump(server):
    """The same from the newest 1.x schema, as a 1.x release set it up."""
    async def install():
        pool = make_pool(server.url)
        await pool.open(wait=True)
        try:
            await run_historical_migrations(pool)
            await prepare_historical_roles(server.url)
        finally:
            await pool.close()

    server.recreate()
    asyncio.run(install())
    account_ids = asyncio.run(_seed_accounts(server))
    assert server.sql("SELECT max(version) FROM schema_migrations") == "52"
    return _archive(server), account_ids


async def _seed_accounts(server) -> list[int]:
    pool = make_pool(server.url)
    await pool.open(wait=True)
    try:
        async with pool.connection() as conn:
            first = (await create_admin(conn, "admin@example.invalid", "synthetic-hash"))["id"]
            second = (await (await conn.execute(
                "INSERT INTO accounts(email,password_hash,is_admin,auth_version) "
                "VALUES('member@example.invalid','synthetic-hash',false,7) RETURNING id")).fetchone())[0]
            await conn.execute("INSERT INTO account_settings(account_id) VALUES(%s)", (second,))
        return [first, second]
    finally:
        await pool.close()


# Each leaves the archive's role schema and data as they are.
REFUSED_LEDGERS = {
    "unknown": ("INSERT INTO schema_migrations (version) VALUES (999999)", "only knows versions up to"),
    "too-old": ("DELETE FROM schema_migrations WHERE version > 51",
                "the oldest the installed release can upgrade is 52"),
    "damaged": ("DELETE FROM schema_migrations WHERE version = 30", "damaged: migration 30 is missing"),
    "empty-ledger": ("DELETE FROM schema_migrations", "no record of applied migrations"),
    "no-ledger": ("DROP TABLE schema_migrations", "no record of applied migrations"),
}


@pytest.fixture(scope="module")
def refused_dumps(server, accounts_dump):
    server.recreate()
    _podman("exec", "-i", server.container, "pg_restore", "-U", "mileage", "-d", "mileage",
            "--exit-on-error", stdin=accounts_dump[0])
    server.sql("CREATE TABLE kept AS SELECT * FROM schema_migrations")
    dumps = {}
    for case, (change, _) in REFUSED_LEDGERS.items():
        server.sql(change)
        dumps[case] = _archive(server, "--exclude-table=kept")
        if case != "no-ledger":
            server.sql("DELETE FROM schema_migrations; INSERT INTO schema_migrations SELECT * FROM kept")
    return dumps


def _cluster_state(database: _Database) -> str:
    """Everything a restore could write: roles, which outlive the database, with
    the transaction that last changed each, and the database's own objects."""
    return database.sql(
        "SELECT string_agg(rolname || ' ' || xmin || ' ' || rolcanlogin, ',' ORDER BY rolname) FROM pg_authid;"
        "SELECT string_agg(nspname, ',' ORDER BY nspname) FROM pg_namespace;"
        "SELECT count(*) FROM pg_class; SELECT count(*) FROM pg_proc; SELECT count(*) FROM pg_extension")


@pytest.mark.parametrize("case", REFUSED_LEDGERS)
def test_unsupported_archive_is_refused_before_anything_changes(tmp_path, server, refused_dumps, case):
    server.recreate()
    before = _cluster_state(server)

    result = _restore(tmp_path, server, refused_dumps[case])

    assert result.returncode == 1
    assert REFUSED_LEDGERS[case][1] in result.stderr
    assert "Nothing was changed" in result.stderr
    assert server.relations() == "0"
    assert _cluster_state(server) == before


def _versions(database: _Database) -> dict[int, int]:
    rows = database.sql("SELECT id, auth_version FROM accounts ORDER BY id").splitlines()
    return {int(row.split("|")[0]): int(row.split("|")[1]) for row in rows}


@pytest.mark.parametrize(
    "overrides",
    [{}, {"VERSION_SPREAD": "1", "OLDER_IMAGE": "1"}, {"OLDER_SCRIPT": "1"}],
    ids=["this-release", "older-image", "older-script"],
)
def test_each_restore_ends_every_earlier_session_and_api_grant(tmp_path, server, accounts_dump, overrides):
    archive, account_ids, before_backup = accounts_dump
    site = _Site(server.url)
    archived = dict(zip(account_ids, [1, 7]))
    seen = []
    old = list(before_backup)
    for _ in range(2):
        server.recreate()
        result = _restore(tmp_path, server, archive, IMAGE_VERSION=NEWEST_MIGRATION, **overrides)
        assert result.returncode == 0, result.stderr
        versions = _versions(server)
        assert versions.keys() == archived.keys()
        assert all(versions[owner] >= archived[owner] + MINIMUM_STEP for owner in archived)
        seen.append(versions)

        assert site.works(old) == [(False, False)] * len(old)
        assert site.refreshes(old) == [False] * len(old)
        assert server.sql("SELECT public.storage_usage_consistent()") == "t"
        # Signing in again works, and must not outlive the next restore.
        old += site.sign_in(account_ids)
        assert site.works(old[-2:]) == [(True, True)] * 2

    assert all(seen[0][owner] != seen[1][owner] for owner in account_ids)
    between = [tokens.grant_id for _, _, tokens in old[2:4]]
    assert server.sql(f"SELECT count(*) FROM api_grants WHERE public_id IN ('{between[0]}', '{between[1]}')") == "0"


def _interrupt(tmp_path: Path, database: _Database, archive: bytes, ready, **overrides: str) -> str:
    """Presses Ctrl+C on a restore once it is ready, and returns its errors."""
    command, env = _command(tmp_path, database, archive, **overrides)
    process = subprocess.Popen(
        command, cwd=tmp_path, env=env, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        # A test run started in the background ignores Ctrl+C, and bash cannot
        # trap a signal it was started ignoring.
        start_new_session=True, preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL),
    )
    try:
        _wait_for_load(process, ready, "the restore never reached the point to interrupt")
        os.killpg(process.pid, signal.SIGINT)
        _, stderr = process.communicate(timeout=20)
    finally:
        if process.poll() is None:
            # SIGTERM lets the script stop the load, which holds its output.
            process.terminate()
            try:
                process.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
    assert process.returncode == 130, stderr
    return stderr


def _assert_restored_and_signed_out(database: _Database, accounts_dump) -> None:
    _, account_ids, before_backup = accounts_dump
    site = _Site(database.url)
    assert site.works(before_backup) == [(False, False)] * 2
    assert site.refreshes(before_backup) == [False] * 2
    assert site.works(site.sign_in(account_ids)) == [(True, True)] * 2
    assert database.sql("SELECT public.storage_usage_consistent()") == "t"


def test_role_bearing_archive_interrupted_during_the_load_is_retried_into_the_same_database(
    tmp_path, server, accounts_dump
):
    archive = accounts_dump[0]
    server.recreate()
    paused = tmp_path / "paused"
    before = _cluster_state(server)

    stderr = _interrupt(
        tmp_path, server, archive, lambda: paused.exists() and server.load_sessions() == "1",
        # Most of this archive is its table of contents, and pg_restore connects
        # only after reading that. The end is in the data of the last table.
        PAUSE_AT=str(len(archive) - 16), PAUSED=str(paused))

    # The roles were prepared, so they are no reason to refuse the retry.
    assert _cluster_state(server) != before
    assert "its result is unclear" in stderr
    # The guide's answer: restart the database, which ends what is left of the
    # load, then run the same command again.
    server.restart()
    assert server.relations() == "0"
    retry = _restore(tmp_path, server, archive)
    assert retry.returncode == 0, retry.stderr
    _assert_restored_and_signed_out(server, accounts_dump)


def test_restore_interrupted_before_the_roles_are_finalized_needs_a_fresh_database(
    tmp_path, server, accounts_dump
):
    archive, account_ids, _ = accounts_dump
    server.recreate()
    finalizing = tmp_path / "finalizing"

    stderr = _interrupt(tmp_path, server, archive, finalizing.exists, PAUSE_FINALIZE=str(finalizing))

    assert "data restored, but restricted-role reconstruction" in stderr
    assert "Keep the app stopped; restore into a fresh database" in stderr
    # The load is committed with the versions of the archive, so old sessions
    # are still good, and the same database is refused.
    assert _versions(server) == dict(zip(account_ids, [1, 7]))
    again = _restore(tmp_path, server, archive)
    assert again.returncode == 1
    assert "not empty; refusing to restore over existing data" in again.stderr
    assert _versions(server) == dict(zip(account_ids, [1, 7]))

    server.recreate()
    fresh = _restore(tmp_path, server, archive)
    assert fresh.returncode == 0, fresh.stderr
    _assert_restored_and_signed_out(server, accounts_dump)


SUPERSEDED = "public.issue_member_invitation(bigint,text,text)"


def test_a_1x_archive_is_migrated_and_given_its_roles_before_the_restore_ends(tmp_path, server, older_dump):
    archive, account_ids = older_dump
    server.recreate()
    (tmp_path / "archive.dump.manifest").write_text("schema_version=52\n")

    result = _restore(tmp_path, server, archive)

    assert result.returncode == 0, result.stderr
    assert f"Restored schema version: {NEWEST_MIGRATION}" in result.stdout
    assert f"migrated the database from schema version 52 to {NEWEST_MIGRATION}" in result.stdout
    assert "start the release this restore used" in result.stdout
    assert "startup migrations" not in result.stdout
    # The manifest describes the archive, not what the restore made of it.
    assert "manifest" not in result.stderr
    assert server.sql(f"SELECT to_regprocedure('{SUPERSEDED}') IS NULL") == "t"
    assert server.sql(
        "SELECT count(*) FROM pg_proc p WHERE pronamespace='public'::regnamespace "
        "AND has_function_privilege('odograph_runtime', p.oid, 'EXECUTE') "
        "AND has_function_privilege('odograph_control', p.oid, 'EXECUTE') "
        "AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.objid=p.oid AND d.deptype='e')") == "0"
    versions = _versions(server)
    assert all(versions[owner] >= MINIMUM_STEP for owner in account_ids)
    site = _Site(server.url)
    assert site.works(site.sign_in(account_ids)) == [(True, True)] * 2
    # What the next start runs: nothing is pending and nothing has drifted.
    asyncio.run(prepare_application_roles(server.url))


def test_an_archive_of_the_same_schema_announces_no_later_migration(tmp_path, server, accounts_dump):
    server.recreate()
    result = _restore(tmp_path, server, accounts_dump[0])

    assert result.returncode == 0, result.stderr
    assert "migrated the database" not in result.stdout and "startup migrations" not in result.stdout


def test_a_restore_that_applies_a_lower_number_says_that_it_migrated(tmp_path, server, accounts_dump):
    newer = tmp_path / "image-migrations"
    shutil.copytree(MIGRATIONS_DIR, newer)
    (newer / "053_late.sql").write_text("-- migration-class: additive\n")
    server.recreate()

    result = _restore(tmp_path, server, accounts_dump[0], IMAGE_MIGRATIONS=str(newer))

    assert result.returncode == 0, result.stderr
    assert f"Restored schema version: {NEWEST_MIGRATION}" in result.stdout
    assert "The restore applied migration 53" in result.stdout
    assert "start the release this restore used" in result.stdout


@pytest.mark.parametrize("dump", ["accounts_dump", "older_dump"], ids=["2.0", "1.x"])
def test_an_archive_that_lost_its_role_state_is_refused_before_anything_changes(tmp_path, server, dump, request):
    archive = request.getfixturevalue(dump)[0]
    server.recreate()
    _podman("exec", "-i", server.container, "pg_restore", "-U", "mileage", "-d", "mileage",
            "--exit-on-error", stdin=archive)
    lost = _archive(server, "--exclude-schema=odograph_service")
    server.recreate()
    before = _cluster_state(server)

    result = _restore(tmp_path, server, lost)

    assert result.returncode == 1
    assert "lacks the managed role state" in result.stderr and "Nothing was changed" in result.stderr
    assert server.relations() == "0"
    assert _cluster_state(server) == before


@pytest.mark.parametrize("table", ["managed_role_state", "recovery_metadata"])
def test_an_archive_with_half_a_role_state_is_refused_before_anything_changes(tmp_path, server, accounts_dump, table):
    server.recreate()
    _podman("exec", "-i", server.container, "pg_restore", "-U", "mileage", "-d", "mileage",
            "--exit-on-error", stdin=accounts_dump[0])
    half = _archive(server, f"--exclude-table=odograph_service.{table}")
    server.recreate()
    before = _cluster_state(server)

    result = _restore(tmp_path, server, half)

    assert result.returncode == 1
    assert "lacks the managed role state" in result.stderr and "Nothing was changed" in result.stderr
    assert server.relations() == "0"
    assert _cluster_state(server) == before


def test_an_archive_of_a_1x_database_that_never_had_roles_is_set_up_by_the_next_start(tmp_path, server):
    async def migrate():
        pool = make_pool(server.url)
        await pool.open(wait=True)
        try:
            await run_historical_migrations(pool)
        finally:
            await pool.close()

    server.recreate()
    asyncio.run(migrate())
    archive = _archive(server)
    server.recreate()

    result = _restore(tmp_path, server, archive)

    assert result.returncode == 0, result.stderr
    assert "startup migrations, if any, will run" in result.stdout
    asyncio.run(prepare_application_roles(server.url))
    assert server.sql("SELECT max(version) FROM schema_migrations") == NEWEST_MIGRATION


def test_a_migration_that_fails_after_the_load_needs_a_fresh_database(tmp_path, server, older_dump):
    archive, account_ids = older_dump
    newer = tmp_path / "image-migrations"
    shutil.copytree(MIGRATIONS_DIR, newer)
    (newer / f"{int(NEWEST_MIGRATION) + 1}_fails.sql").write_text("SELECT 1/0;")
    server.recreate()

    result = _restore(tmp_path, server, archive, IMAGE_MIGRATIONS=str(newer))

    assert result.returncode == 1
    assert "data restored, but restricted-role reconstruction, migrations" in result.stderr
    assert "Keep the app stopped; restore into a fresh database" in result.stderr
    assert "Restore complete" not in result.stdout
    # Nothing of the step that failed is left, and no session was ended.
    assert server.sql("SELECT max(version) FROM schema_migrations") == "52"
    assert _versions(server) == dict(zip(account_ids, [1, 7]))
    again = _restore(tmp_path, server, archive)
    assert again.returncode == 1
    assert "not empty; refusing to restore over existing data" in again.stderr

    server.recreate()
    fresh = _restore(tmp_path, server, archive)
    assert fresh.returncode == 0, fresh.stderr


def _plain_accounts_dump(server: _Database, version: str) -> bytes:
    """An archive with accounts but no service schema, as v0.8 to v0.11 made.
    Only a 1.x image still restores one."""
    server.recreate()
    server.sql(
        "CREATE TABLE schema_migrations (version int PRIMARY KEY, applied_at timestamptz DEFAULT now());"
        "INSERT INTO schema_migrations (version) SELECT generate_series(1, 21);"
        "CREATE TABLE accounts (id int PRIMARY KEY, auth_version bigint NOT NULL DEFAULT 1 CHECK (auth_version > 0));"
        f"INSERT INTO accounts VALUES (1, 1), (2, {version})"
    )
    archive = _podman("exec", server.container, "pg_dump", "-U", "mileage", "-d", "mileage", "-Fc")
    server.recreate()
    return archive


def test_an_archive_from_before_the_service_schema_has_its_versions_advanced(tmp_path, server):
    archive = _plain_accounts_dump(server, "7")
    seen = []
    for _ in range(2):
        server.recreate()
        result = _restore(tmp_path, server, archive, OLDER_IMAGE="1")
        assert result.returncode == 0, result.stderr
        seen.append(_versions(server))

    assert all(versions[1] >= 1 + MINIMUM_STEP and versions[2] == versions[1] + 6 for versions in seen)
    assert seen[0][1] != seen[1][1]


def test_an_archive_whose_accounts_have_no_version_column_is_restored(tmp_path, server):
    server.recreate()
    server.sql(
        "CREATE TABLE schema_migrations (version int PRIMARY KEY, applied_at timestamptz DEFAULT now());"
        "INSERT INTO schema_migrations (version) VALUES (1);"
        "CREATE TABLE accounts (id int PRIMARY KEY, email text NOT NULL);"
        "INSERT INTO accounts VALUES (1, 'one@example.invalid'), (2, 'two@example.invalid')"
    )
    archive = _podman("exec", server.container, "pg_dump", "-U", "mileage", "-d", "mileage", "-Fc")
    server.recreate()

    result = _restore(tmp_path, server, archive, OLDER_IMAGE="1")

    assert result.returncode == 0, result.stderr
    assert "Restore complete" in result.stdout
    assert server.sql("SELECT string_agg(id || ' ' || email, ',' ORDER BY id) FROM accounts") == (
        "1 one@example.invalid,2 two@example.invalid")


def test_a_version_past_the_column_range_stops_the_restore(tmp_path, server):
    archive = _plain_accounts_dump(server, str(2**63 - MINIMUM_STEP))

    result = _restore(tmp_path, server, archive, OLDER_IMAGE="1")

    assert result.returncode == 1
    assert "bigint out of range" in result.stderr
    assert "data restored" in result.stderr
    assert "Keep the app stopped; restore into a fresh database" in result.stderr
    assert "Restore complete" not in result.stdout
    # One statement, so no account was moved without the others.
    assert _versions(server) == {1: 1, 2: 2**63 - MINIMUM_STEP}
