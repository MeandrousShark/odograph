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
from app.application_roles import application_role_pools
from app.auth import AuthRedirect, require_user
from app.db import MIGRATIONS_DIR, make_pool, run_migrations
from tests.auth_db_fixtures import auth_config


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
import os
import app.application_roles as roles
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


@pytest.mark.parametrize(
    ("ledger", "message"),
    [
        ("SELECT generate_series(1, 52) UNION SELECT 999999", "only knows versions up to"),
        ("SELECT generate_series(1, 51)", "the oldest the installed release can upgrade is 52"),
        ("SELECT generate_series(1, 52) EXCEPT SELECT 30", "damaged: migration 30 is missing"),
        ("SELECT 1 WHERE false", "no record of applied migrations"),
        (None, "no record of applied migrations"),
    ],
    ids=["unknown", "too-old", "damaged", "empty-ledger", "no-ledger"],
)
def test_unsupported_archive_is_refused_before_anything_changes(tmp_path, database, ledger, message):
    database.sql("CREATE TABLE points (id int)")
    if ledger is not None:
        database.sql(
            "CREATE TABLE schema_migrations (version int PRIMARY KEY, applied_at timestamptz DEFAULT now());"
            f"INSERT INTO schema_migrations (version) {ledger}"
        )
    archive = _podman("exec", database.container, "pg_dump", "-U", "mileage", "-d", "mileage", "-Fc")
    database.recreate()

    result = _restore(tmp_path, database, archive)

    assert result.returncode == 1
    assert message in result.stderr
    assert "Nothing was changed" in result.stderr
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


@pytest.fixture(scope="module")
def accounts_dump(server):
    """An archive of the real schema with two signed-in accounts."""
    async def seed() -> list[int]:
        pool = make_pool(server.url)
        await pool.open(wait=True)
        try:
            await run_migrations(pool)
            async with application_role_pools(server.url) as roles:
                async with roles.control.connection() as conn:
                    first = (await create_admin(conn, "admin@example.invalid", "synthetic-hash"))["id"]
            async with pool.connection() as conn:
                second = (await (await conn.execute(
                    "INSERT INTO accounts(email,password_hash,is_admin,auth_version) "
                    "VALUES('member@example.invalid','synthetic-hash',false,7) RETURNING id")).fetchone())[0]
                await conn.execute("INSERT INTO account_settings(account_id) VALUES(%s)", (second,))
            return [first, second]
        finally:
            await pool.close()

    server.recreate()
    account_ids = asyncio.run(seed())
    issued = _Site(server.url).sign_in(account_ids)
    assert _Site(server.url).works(issued) == [(True, True)] * 2
    archive = _podman("exec", server.container, "pg_dump", "-U", "mileage", "-d", "mileage", "-Fc")
    return archive, account_ids, issued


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
