"""scripts/restore_database.sh against a real PostgreSQL.

A stand-in for Compose passes every database command to a task-owned
container, so the real script, pg_restore and server decide what a failed
load leaves behind. Only the app image's answers are canned.
"""
from __future__ import annotations

import os
import secrets
import signal
import subprocess
import time
from pathlib import Path

import pytest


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
            *odograph-newest-migration*) echo "odograph-newest-migration $IMAGE_VERSION" ;;
            *) exit 1 ;;
        esac
        ;;
    exec)
        shift 3
        case "$*" in
            *--single-transaction*)
                if [ -n "${PAUSE_AT:-}" ]; then
                    { head -c "$PAUSE_AT"; : > "$PAUSED"; until [ -e "$PAUSED.over" ]; do sleep 0.1; done; cat; } |
                        sh -c 'echo $$ > "$PAUSED.client"; exec podman exec -i "$CONTAINER" "$@"' sh "$@"
                    exit "${PIPESTATUS[1]}"
                fi
                ;;
        esac
        exec podman exec -i "$CONTAINER" "$@"
        ;;
    *) exit 1 ;;
esac
"""


def _podman(*args: str, stdin: bytes | None = None) -> bytes:
    result = subprocess.run(["podman", *args], input=stdin, capture_output=True, timeout=50)
    assert result.returncode == 0, result.stderr.decode(errors="replace")
    return result.stdout


class _Database:
    def __init__(self, container: str):
        self.container = container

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
        yield _Database(container)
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
        **overrides,
    }
    return ["bash", str(RESTORE_SCRIPT), "--skip-checksum", str(path)], env


def _restore(tmp_path: Path, database: _Database, archive: bytes, **overrides: str):
    command, env = _command(tmp_path, database, archive, **overrides)
    return subprocess.run(command, cwd=tmp_path, env=env, capture_output=True, text=True, timeout=50)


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


@pytest.mark.parametrize("missing", ["quarter", "last-byte"])
def test_cut_off_archive_restores_nothing_and_can_be_retried(tmp_path, database, dump, missing):
    cut = dump[: len(dump) * 3 // 4] if missing == "quarter" else dump[:-1]

    result = _restore(tmp_path, database, cut)

    assert result.returncode != 0
    assert "pg_restore: error:" in result.stderr
    assert "nothing was restored" in result.stderr
    _assert_empty_then_retry(tmp_path, database, dump)


def test_newer_archive_is_refused_before_anything_changes(tmp_path, database, dump):
    result = _restore(tmp_path, database, dump, IMAGE_VERSION="51")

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
        deadline = time.monotonic() + 30
        while not (paused.exists() and database.load_sessions() == "1"):
            assert time.monotonic() < deadline, "the load never opened its session"
            time.sleep(0.1)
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
