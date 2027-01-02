from __future__ import annotations

import hashlib
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from app.db import FIRST_2_0_MIGRATION, SCHEMA_FLOOR, SchemaRefusedError, check_ledger
from tests.ledger_cases import LEDGER_CASES, TO_52


REPO_ROOT = Path(__file__).resolve().parents[1]
BACKUP_SCRIPT = REPO_ROOT / "scripts" / "backup_database.sh"
RESTORE_SCRIPT = REPO_ROOT / "scripts" / "restore_database.sh"


def _inherited_path() -> str:
    return os.environ.get("PATH", "/usr/bin:/bin")


# ---------------------------------------------------------------------------
# Fake compose frontend
#
# One dispatch body, reused by every fake so behavior is configured entirely
# through env vars set per test rather than by writing bespoke scripts. Each
# invocation is logged as one "$*"-joined line (not "$@") so a single log
# entry maps to a single compose invocation, which is what the ordering/
# absence assertions below need.
# ---------------------------------------------------------------------------

_CORE_DISPATCH = r"""
log_line() {
    printf '%s\n' "$*" >> "${FAKE_LOG:?FAKE_LOG not set}"
}

export FAKE_SELF="$0"
cmd="${1-}"
[ "$#" -ge 1 ] && shift

case "$cmd" in
    version)
        log_line "version $*"
        exit 0
        ;;
    ps)
        log_line "ps $*"
        code="${FAKE_PS_EXIT:-0}"
        if [ "$code" -ne 0 ]; then
            exit "$code"
        fi
        if [ "${FAKE_PS_OUTPUT+x}" = x ]; then
            printf '%s\n' "$FAKE_PS_OUTPUT"
        elif [[ " $* " == *" --quiet "* ]]; then
            printf '%s\n' "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
        else
            printf 'project-db-1|running|db|db\n'
            printf '%s|%s|%s|%s\n' \
                "${FAKE_APP_NAME:-project-app-1}" \
                "${FAKE_APP_STATE:-exited}" \
                "${FAKE_APP_SERVICE:-app}" \
                "${FAKE_APP_DOCKER_SERVICE-${FAKE_APP_SERVICE:-app}}"
        fi
        exit 0
        ;;
    config)
        log_line "config $*"
        code="${FAKE_CONFIG_EXIT:-0}"
        if [ "$code" -ne 0 ]; then
            exit "$code"
        fi
        if [ "$*" = "--services" ]; then
            if [ "${FAKE_COMPOSE_SERVICES+x}" = x ]; then
                printf '%s\n' "$FAKE_COMPOSE_SERVICES"
            else
                printf 'db\napp\n'
            fi
            exit 0
        fi
        exit 99
        ;;
    inspect)
        log_line "inspect $*"
        code="${FAKE_INSPECT_EXIT:-0}"
        if [ "$code" -ne 0 ]; then
            exit "$code"
        fi
        if [ "${FAKE_INSPECT_OUTPUT+x}" = x ]; then
            printf '%s\n' "$FAKE_INSPECT_OUTPUT"
        else
            printf '%s\n' "${FAKE_INSPECT_STATUS:-exited}"
        fi
        exit 0
        ;;
    run)
        log_line "run $*"
        case "$*" in
            *prepare-restore*) exit "${FAKE_PREPARE_RESTORE_EXIT:-0}" ;;
            *finalize-restore*)
                [ -z "${FAKE_SIGNAL_AT_FINALIZE:-}" ] || kill -TERM "$PPID"
                exit "${FAKE_FINALIZE_RESTORE_EXIT:-0}"
                ;;
            *odograph-newest-migration*|*odograph-schema-policy*)
                # A tree that stands for the image's own answers the real snippets.
                if [ -n "${FAKE_APP_TREE:-}" ]; then
                    cd "$FAKE_APP_TREE" && exec "$FAKE_PYTHON" -c "${!#}"
                fi
                ;;&
            *odograph-schema-policy*)
                printf 'a line from the frontend\n%s\n' "${FAKE_POLICY_ANSWER-odograph-schema-policy 52 $(seq -s ' ' 1 52) end}"
                exit "${FAKE_POLICY_EXIT:-0}"
                ;;
            *odograph-newest-migration*)
                printf 'a line from the frontend\n%s\n' "${FAKE_IMAGE_ANSWER-odograph-newest-migration ${FAKE_IMAGE_VERSION:-52}}"
                exit "${FAKE_IMAGE_EXIT:-0}"
                ;;
            *) exit 99 ;;
        esac
        ;;
    exec)
        # A shell in the container runs for real; the pg_restore it calls is
        # the shim beside this fake, which logs the call as its own exec line.
        if [ "${3-}" = "sh" ]; then
            log_line "exec $1 $2 sh"
            case "$*" in
                *--single-transaction*) output=load ;;
                *--data-only*) output=ledger ;;
                *) output=toc ;;
            esac
            shift 3
            if [ "${FAKE_CUT_OUTPUT:-}" = "$output" ]; then
                sh "$@" | sed -e '/odograph-output-complete/d' -e '/odograph-restore-exit/d'
                exit "${PIPESTATUS[0]}"
            fi
            if [ "$output" = load ] && [ -n "${FAKE_CLIENT_EXIT:-}" ]; then
                sh "$@"
                echo "a message from the frontend"
                exit "$FAKE_CLIENT_EXIT"
            fi
            exec sh "$@"
        fi
        log_line "exec $*"
        is_runtime=0
        if [ "${1-}" = "-T" ]; then
            shift
        elif [ "${1-}" = "-i" ]; then
            shift
            is_runtime=1
        fi
        if [ "$is_runtime" -eq 1 ] && [ -n "${FAKE_MISSING_CONTAINER:-}" ] && [ "${1-}" = "$FAKE_MISSING_CONTAINER" ]; then
            exit 125
        fi
        [ "$#" -ge 1 ] && shift
        tool="${1-}"
        [ "$#" -ge 1 ] && shift
        if [ -n "${FAKE_TOOL_RAN:-}" ]; then
            : > "$FAKE_TOOL_RAN"
        fi
        case "$tool" in
            pg_dump)
                if [ -n "${FAKE_PG_DUMP_STARTED:-}" ]; then
                    : > "$FAKE_PG_DUMP_STARTED"
                fi
                if [ -n "${FAKE_PG_DUMP_WAIT_FOR:-}" ]; then
                    while [ ! -e "$FAKE_PG_DUMP_WAIT_FOR" ]; do sleep 0.02; done
                fi
                code="${FAKE_PG_DUMP_EXIT:-0}"
                if [ "$code" -ne 0 ]; then
                    exit "$code"
                fi
                if [ -n "${FAKE_ARCHIVE_FILE:-}" ]; then
                    cat -- "$FAKE_ARCHIVE_FILE"
                else
                    printf 'FAKE ARCHIVE BYTES\n'
                fi
                exit 0
                ;;
            pg_restore)
                is_list=0
                is_ledger=0
                for a in "$@"; do
                    if [ "$a" = "--list" ]; then
                        is_list=1
                    fi
                    if [ "$a" = "--data-only" ]; then
                        is_ledger=1
                    fi
                done
                if [ "$is_list" -eq 1 ]; then
                    if [ -n "${FAKE_STDIN_CAPTURE_LIST:-}" ]; then
                        cat > "$FAKE_STDIN_CAPTURE_LIST"
                    else
                        cat > /dev/null
                    fi
                    code="${FAKE_PG_RESTORE_LIST_EXIT:-0}"
                    if [ "$code" -ne 0 ]; then
                        exit "$code"
                    fi
                    printf '%s\n' "${FAKE_TOC_CONTENT:-1; 0 0 TABLE public trips mileage
2; 0 0 TABLE public schema_migrations mileage}"
                    exit 0
                elif [ "$is_ledger" -eq 1 ]; then
                    cat > /dev/null
                    if [ "${FAKE_LEDGER+x}" = x ]; then
                        printf '%s\n' "$FAKE_LEDGER"
                    else
                        printf 'SET row_security = off;\n'
                        printf 'COPY public.schema_migrations (version, applied_at) FROM stdin;\n'
                        for version in ${FAKE_ARCHIVE_VERSIONS:-$(seq 1 "${FAKE_ARCHIVE_VERSION:-52}")}; do
                            printf '%s\t2026-01-01 00:00:00+00\n' "$version"
                        done
                        printf '\\.\n'
                    fi
                    exit "${FAKE_LEDGER_EXIT:-0}"
                else
                    if [ -n "${FAKE_STDIN_CAPTURE_RESTORE:-}" ]; then
                        cat > "$FAKE_STDIN_CAPTURE_RESTORE"
                    else
                        cat > /dev/null
                    fi
                    if [ -n "${FAKE_LOAD_STARTED:-}" ]; then
                        : > "$FAKE_LOAD_STARTED"
                        sleep 60
                    fi
                    if [ "${FAKE_PG_RESTORE_EXIT:-0}" -ne 0 ]; then
                        printf 'pg_restore: error: fake failure\n' >&2
                    fi
                    exit "${FAKE_PG_RESTORE_EXIT:-0}"
                fi
                ;;
            psql)
                sql="${!#}"
                case "$sql" in
                    *pg_roles*)
                        printf '%s\n' "${FAKE_BACKUP_PRIVILEGE:-full-instance}"
                        exit 0
                        ;;
                    *"version <> ALL"*)
                        printf '%s\n' "${FAKE_ADDED_VERSIONS:-}"
                        exit "${FAKE_ADDED_EXIT:-0}"
                        ;;
                    *schema_migrations*)
                        code="${FAKE_SCHEMA_QUERY_EXIT:-0}"
                        if [ "$code" -ne 0 ]; then
                            exit "$code"
                        fi
                        printf '%s\n' "${FAKE_SCHEMA_VERSION:-0}"
                        exit 0
                        ;;
                    *pg_depend*)
                        if grep -q -- '--single-transaction' "$FAKE_LOG"; then
                            printf '%s\n' "${FAKE_TARGET_AFTER_LOAD-empty}"
                        else
                            printf '%s\n' "${FAKE_EMPTY_TARGET_RESULT-empty}"
                        fi
                        exit 0
                        ;;
                    *odograph-signed-out*)
                        [ -z "${FAKE_SIGNAL_AT_SIGN_OUT:-}" ] || kill -TERM "$PPID"
                        printf '%s\n' "${FAKE_SIGN_OUT_ANSWER-odograph-signed-out}"
                        exit "${FAKE_SIGN_OUT_EXIT:-0}"
                        ;;
                    *pg_stat_activity*)
                        printf '%s\n' "${FAKE_SESSION_STATE-ended}"
                        exit 0
                        ;;
                    *"CREATE SCHEMA"*)
                        exit "${FAKE_BOOTSTRAP_EXIT:-0}"
                        ;;
                    "SHOW server_version")
                        code="${FAKE_SERVER_QUERY_EXIT:-0}"
                        if [ "$code" -ne 0 ]; then
                            exit "$code"
                        fi
                        printf '%s\n' "${FAKE_SERVER_VERSION:-16.4}"
                        exit 0
                        ;;
                    "SELECT postgis_lib_version()")
                        code="${FAKE_POSTGIS_QUERY_EXIT:-0}"
                        if [ "$code" -ne 0 ]; then
                            exit "$code"
                        fi
                        printf '%s\n' "${FAKE_POSTGIS_VERSION:-3.4.2}"
                        exit 0
                        ;;
                    *ANALYZE*)
                        exit "${FAKE_ANALYZE_EXIT:-0}"
                        ;;
                    *)
                        printf 'fake psql: unrecognized query: %s\n' "$sql" >&2
                        exit 1
                        ;;
                esac
                ;;
            pg_isready)
                exit "${FAKE_PG_ISREADY_EXIT:-0}"
                ;;
            *)
                printf 'fake compose: unrecognized tool: %s\n' "$tool" >&2
                exit 1
                ;;
        esac
        ;;
    *)
        printf 'fake compose: unrecognized subcommand: %s\n' "$cmd" >&2
        exit 1
        ;;
esac
""".strip("\n")


def _write_executable(path: Path, content: str) -> Path:
    path.write_text(content + "\n")
    path.chmod(0o755)
    return path


def _install_container_shim(bin_dir: Path) -> None:
    """The pg_restore a shell inside the fake container finds."""
    _write_executable(
        bin_dir / "pg_restore",
        '#!/usr/bin/env bash\nexec "$FAKE_SELF" exec -T db pg_restore "$@"',
    )


def install_single_word_fake(bin_dir: Path, name: str = "fake-compose") -> Path:
    """A one-word compose frontend, e.g. podman-compose or a COMPOSE_CMD override target."""
    _install_container_shim(bin_dir)
    return _write_executable(
        bin_dir / name,
        "#!/usr/bin/env bash\nset -u\n" + _CORE_DISPATCH,
    )


def install_docker_fake(bin_dir: Path) -> Path:
    """docker's "compose" is a subcommand, so shift it before the shared dispatch."""
    _install_container_shim(bin_dir)
    return _write_executable(
        bin_dir / "docker",
        '#!/usr/bin/env bash\nset -u\nif [ "${1-}" = "compose" ]; then shift; fi\n' + _CORE_DISPATCH,
    )


def install_podman_compose_fake(bin_dir: Path) -> Path:
    return install_single_word_fake(bin_dir, "podman-compose")


def install_always_fail_fake(bin_dir: Path, name: str) -> Path:
    """A decoy that errors loudly if ever invoked, to prove it was bypassed."""
    return _write_executable(
        bin_dir / name,
        f'#!/usr/bin/env bash\necho "error: {name} decoy should never be invoked: $*" >&2\nexit 99\n',
    )


def install_scripts(tmp_path: Path) -> tuple[Path, Path]:
    scripts_dir = tmp_path / "scripts"
    scripts_dir.mkdir()
    backup_path = _write_executable(scripts_dir / "backup_database.sh", BACKUP_SCRIPT.read_text())
    restore_path = _write_executable(scripts_dir / "restore_database.sh", RESTORE_SCRIPT.read_text())
    (tmp_path / "compose.yaml").write_text("services: {}\n")
    return backup_path, restore_path


def install_signalling_ln(bin_dir: Path) -> Path:
    real_ln = shutil.which("ln", path=_inherited_path())
    assert real_ln
    return _write_executable(
        bin_dir / "ln",
        "#!/usr/bin/env bash\n"
        "set -u\n"
        'target="${2-}"\n'
        'case "$target" in\n'
        '    *.sha256) link_kind=sidecar ;;\n'
        '    *.manifest) link_kind=manifest ;;\n'
        '    *.dump) link_kind=archive ;;\n'
        '    *) link_kind=none ;;\n'
        'esac\n'
        'if [ "$link_kind" = "${RACE_DIRECTORY_AT_LINK:-}" ]; then\n'
        '    if [ "${RACE_DIRECTORY_KIND:-}" = symlink ]; then\n'
        '        "$REAL_LN" -s "${FOREIGN_DIRECTORY:?}" "$target"\n'
        '    else\n'
        '        mkdir -- "$target"\n'
        '        printf "FOREIGN OUTPUT\\n" > "$target/preserve-me"\n'
        '    fi\n'
        'fi\n'
        '"$REAL_LN" "$@"\n'
        "result=$?\n"
        '[ "$result" -eq 0 ] || exit "$result"\n'
        'if [ "$link_kind" = "${SIGNAL_AFTER_LINK:-}" ]; then\n'
        '    if [ "${REPLACE_LINK_WITH_FOREIGN:-}" = "$link_kind" ]; then\n'
        '        rm -f -- "$target"\n'
        "        printf 'FOREIGN OUTPUT\\n' > \"$target\"\n"
        "    fi\n"
        '    kill -TERM "$PPID"\n'
        "fi\n"
        'exit "$result"\n',
    )


def base_env(
    bin_dir: Path,
    log_path: Path,
    compose_cmd: str | None = None,
    system_path: str | None = None,
    **overrides: str,
) -> dict:
    path = system_path if system_path is not None else _inherited_path()
    env = {
        "PATH": f"{bin_dir}{os.pathsep}{path}",
        "FAKE_LOG": str(log_path),
    }
    if compose_cmd is not None:
        env["COMPOSE_CMD"] = compose_cmd
    env.update(overrides)
    return env


def run_script(script: Path, args: list[str], cwd: Path, env: dict) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", str(script), *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )


def read_log(log_path: Path) -> list[str]:
    if not log_path.exists():
        return []
    return [line for line in log_path.read_text().splitlines() if line]


def exec_lines(log_path: Path) -> list[str]:
    return [line for line in read_log(log_path) if line.startswith("exec ")]


def mode_bits(path: Path) -> str:
    return oct(path.stat().st_mode & 0o777)[2:].zfill(3)


def make_archive_source(tmp_path: Path, content: bytes, name: str = "fake_pg_dump_output.bin") -> Path:
    path = tmp_path / name
    path.write_bytes(content)
    return path


FAKE_ARCHIVE_BYTES = bytes(range(256)) * 4  # binary, includes NUL, to prove -T fidelity


def write_archive_with_sidecar(dest_dir: Path, name: str, content: bytes) -> tuple[Path, Path]:
    dest_dir.mkdir(parents=True, exist_ok=True)
    archive = dest_dir / name
    archive.write_bytes(content)
    digest = hashlib.sha256(content).hexdigest()
    sidecar = dest_dir / f"{name}.sha256"
    sidecar.write_text(f"{digest}  {name}\n")
    return archive, sidecar


def assert_successful_backup(archive: Path, expected_bytes: bytes) -> dict:
    sidecar = archive.with_name(archive.name + ".sha256")
    manifest = archive.with_name(archive.name + ".manifest")
    assert archive.is_file()
    assert sidecar.is_file()
    assert manifest.is_file()

    assert archive.read_bytes() == expected_bytes
    assert mode_bits(archive) == "600"
    assert mode_bits(sidecar) == "600"
    assert mode_bits(manifest) == "600"

    hash_field, name_field = sidecar.read_text().strip().split("  ", 1)
    assert hash_field == hashlib.sha256(expected_bytes).hexdigest()
    assert name_field == archive.name

    manifest_data = dict(
        line.split("=", 1) for line in manifest.read_text().splitlines() if "=" in line
    )
    assert set(manifest_data.keys()) == {
        "created_utc",
        "archive",
        "schema_version",
        "backup_scope",
        "postgres_version",
        "postgis_version",
        "source_ref",
    }
    assert manifest_data["archive"] == archive.name
    return manifest_data


# ---------------------------------------------------------------------------
# Compose autodetection / COMPOSE_CMD override
# ---------------------------------------------------------------------------


def test_backup_autodetects_docker_compose(tmp_path):
    backup_script, _ = install_scripts(tmp_path)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    install_docker_fake(bin_dir)
    log_path = tmp_path / "fake.log"
    archive_src = make_archive_source(tmp_path, FAKE_ARCHIVE_BYTES)

    env = base_env(bin_dir, log_path, compose_cmd=None, FAKE_ARCHIVE_FILE=str(archive_src))
    result = run_script(backup_script, [], tmp_path, env)

    assert result.returncode == 0, result.stderr
    match = re.search(r"backups/mileage-\d{8}T\d{6}Z\.dump", result.stdout)
    assert match
    assert_successful_backup(tmp_path / match.group(0), FAKE_ARCHIVE_BYTES)

    log = read_log(log_path)
    assert any(line.startswith("version") for line in log)
    assert any("pg_dump" in line for line in log)


def test_backup_falls_back_to_podman_compose_when_docker_compose_unavailable(tmp_path):
    backup_script, _ = install_scripts(tmp_path)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    install_always_fail_fake(bin_dir, "docker")
    install_podman_compose_fake(bin_dir)
    log_path = tmp_path / "fake.log"
    archive_src = make_archive_source(tmp_path, FAKE_ARCHIVE_BYTES)

    env = base_env(
        bin_dir, log_path, compose_cmd=None,
        FAKE_ARCHIVE_FILE=str(archive_src),
    )
    result = run_script(backup_script, [], tmp_path, env)

    assert result.returncode == 0, result.stderr
    match = re.search(r"backups/mileage-\d{8}T\d{6}Z\.dump", result.stdout)
    assert match
    assert_successful_backup(tmp_path / match.group(0), FAKE_ARCHIVE_BYTES)

    log = read_log(log_path)
    assert not any(line.startswith("version") for line in log)
    assert any("pg_dump" in line for line in log)


def test_backup_compose_cmd_override_bypasses_autodetection(tmp_path):
    backup_script, _ = install_scripts(tmp_path)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    # Decoys that would fail loudly if invoked, proving the override wins
    # even when both real command forms are also present on PATH.
    install_always_fail_fake(bin_dir, "docker")
    install_always_fail_fake(bin_dir, "podman-compose")
    override = install_single_word_fake(bin_dir, "fake-compose")
    log_path = tmp_path / "fake.log"
    archive_src = make_archive_source(tmp_path, FAKE_ARCHIVE_BYTES)

    env = base_env(bin_dir, log_path, compose_cmd=str(override), FAKE_ARCHIVE_FILE=str(archive_src))
    result = run_script(backup_script, [], tmp_path, env)

    assert result.returncode == 0, result.stderr
    match = re.search(r"backups/mileage-\d{8}T\d{6}Z\.dump", result.stdout)
    assert match
    assert_successful_backup(tmp_path / match.group(0), FAKE_ARCHIVE_BYTES)


def test_restore_verify_only_uses_compose_cmd_override(tmp_path):
    _, restore_script = install_scripts(tmp_path)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    install_always_fail_fake(bin_dir, "docker")
    install_always_fail_fake(bin_dir, "podman-compose")
    override = install_single_word_fake(bin_dir, "fake-compose")
    log_path = tmp_path / "fake.log"
    archive, _ = write_archive_with_sidecar(tmp_path / "d", "mileage-x.dump", FAKE_ARCHIVE_BYTES)

    env = base_env(bin_dir, log_path, compose_cmd=str(override))
    result = run_script(restore_script, ["--verify-only", str(archive)], tmp_path, env)

    assert result.returncode == 0, result.stderr


# ---------------------------------------------------------------------------
# Direct container runtime / CONTAINER_RUNTIME override
# ---------------------------------------------------------------------------


def test_backup_container_autodetects_podman_without_compose_frontend(tmp_path):
    backup_script, _ = install_scripts(tmp_path)
    (tmp_path / "compose.yaml").unlink()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    install_single_word_fake(bin_dir, "podman")
    install_always_fail_fake(bin_dir, "docker")
    install_always_fail_fake(bin_dir, "podman-compose")
    log_path = tmp_path / "fake.log"
    archive_src = make_archive_source(tmp_path, FAKE_ARCHIVE_BYTES)
    archive = tmp_path / "backups" / "container-podman.dump"

    env = base_env(
        bin_dir,
        log_path,
        FAKE_ARCHIVE_FILE=str(archive_src),
        FAKE_SCHEMA_VERSION="21",
        FAKE_SERVER_VERSION="16.4.1",
        FAKE_POSTGIS_VERSION="3.4.3",
    )
    result = run_script(
        backup_script,
        ["--container", "db", "--output", str(archive)],
        tmp_path,
        env,
    )

    assert result.returncode == 0, result.stderr
    manifest_data = assert_successful_backup(archive, FAKE_ARCHIVE_BYTES)
    assert manifest_data["schema_version"] == "21"
    assert manifest_data["postgres_version"] == "16.4.1"
    assert manifest_data["postgis_version"] == "3.4.3"

    log = read_log(log_path)
    assert not any(line.startswith("version") for line in log)
    execs = exec_lines(log_path)
    assert execs
    for line in execs:
        assert line.startswith("exec -i db ")
        assert " -T " not in f" {line} "


def test_backup_container_uses_docker_runtime_override(tmp_path):
    backup_script, _ = install_scripts(tmp_path)
    (tmp_path / "compose.yaml").unlink()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    install_docker_fake(bin_dir)
    install_always_fail_fake(bin_dir, "podman")
    install_always_fail_fake(bin_dir, "podman-compose")
    log_path = tmp_path / "fake.log"
    archive_src = make_archive_source(tmp_path, FAKE_ARCHIVE_BYTES)
    archive = tmp_path / "backups" / "container-docker.dump"

    env = base_env(
        bin_dir,
        log_path,
        FAKE_ARCHIVE_FILE=str(archive_src),
        CONTAINER_RUNTIME="docker",
    )
    result = run_script(
        backup_script,
        ["--container", "db", "--output", str(archive)],
        tmp_path,
        env,
    )

    assert result.returncode == 0, result.stderr
    assert_successful_backup(archive, FAKE_ARCHIVE_BYTES)
    log = read_log(log_path)
    assert not any(line.startswith("version") for line in log)
    execs = exec_lines(log_path)
    assert execs
    assert all(line.startswith("exec -i db ") for line in execs)


@pytest.mark.parametrize("preexisting_member", ["archive", "sidecar", "manifest"])
def test_backup_container_refuses_to_overwrite_existing_member(tmp_path, preexisting_member):
    backup_script, _ = install_scripts(tmp_path)
    (tmp_path / "compose.yaml").unlink()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    install_single_word_fake(bin_dir, "podman")
    log_path = tmp_path / "fake.log"
    archive_src = make_archive_source(tmp_path, FAKE_ARCHIVE_BYTES)

    out_dir = tmp_path / "existing_backups"
    out_dir.mkdir()
    archive = out_dir / "mileage-existing.dump"
    sidecar = archive.with_name(archive.name + ".sha256")
    manifest = archive.with_name(archive.name + ".manifest")
    members = {"archive": archive, "sidecar": sidecar, "manifest": manifest}
    members[preexisting_member].write_text("PREEXISTING")

    env = base_env(bin_dir, log_path, FAKE_ARCHIVE_FILE=str(archive_src))
    result = run_script(
        backup_script,
        ["--container", "db", "--output", str(archive)],
        tmp_path,
        env,
    )

    assert result.returncode != 0
    assert members[preexisting_member].read_text() == "PREEXISTING"
    for name, path in members.items():
        if name != preexisting_member:
            assert not path.exists()
    assert read_log(log_path) == []


@pytest.mark.parametrize(
    ("failure_var", "failure_code"),
    [
        ("FAKE_PG_DUMP_EXIT", "3"),
        ("FAKE_PG_RESTORE_LIST_EXIT", "5"),
        ("FAKE_SERVER_QUERY_EXIT", "7"),
        ("FAKE_POSTGIS_QUERY_EXIT", "8"),
    ],
)
def test_backup_container_failure_cleans_up_all_artifacts(
    tmp_path, failure_var, failure_code
):
    backup_script, _ = install_scripts(tmp_path)
    (tmp_path / "compose.yaml").unlink()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    install_single_word_fake(bin_dir, "podman")
    log_path = tmp_path / "fake.log"
    archive_src = make_archive_source(tmp_path, FAKE_ARCHIVE_BYTES)
    archive = tmp_path / "backups" / "container-failure.dump"

    env = base_env(
        bin_dir,
        log_path,
        FAKE_ARCHIVE_FILE=str(archive_src),
        **{failure_var: failure_code},
    )
    result = run_script(
        backup_script,
        ["--container", "db", "--output", str(archive)],
        tmp_path,
        env,
    )

    assert result.returncode != 0
    _assert_no_backup_artifacts(archive.parent)


def test_backup_container_missing_container_fails_before_tool_and_cleans_up(tmp_path):
    backup_script, _ = install_scripts(tmp_path)
    (tmp_path / "compose.yaml").unlink()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    install_single_word_fake(bin_dir, "podman")
    log_path = tmp_path / "fake.log"
    tool_marker = tmp_path / "tool-ran"
    archive_src = make_archive_source(tmp_path, FAKE_ARCHIVE_BYTES)
    archive = tmp_path / "backups" / "missing-container.dump"

    env = base_env(
        bin_dir,
        log_path,
        FAKE_ARCHIVE_FILE=str(archive_src),
        FAKE_MISSING_CONTAINER="missing-db",
        FAKE_TOOL_RAN=str(tool_marker),
    )
    result = run_script(
        backup_script,
        ["--container", "missing-db", "--output", str(archive)],
        tmp_path,
        env,
    )

    assert result.returncode != 0
    assert not tool_marker.exists()
    log = read_log(log_path)
    assert len(log) == 1
    assert log[0].startswith("exec -i missing-db psql -X ")
    _assert_no_backup_artifacts(archive.parent)


def test_backup_container_missing_runtime_fails_before_creating_output(tmp_path):
    backup_script, _ = install_scripts(tmp_path)
    (tmp_path / "compose.yaml").unlink()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "bash").symlink_to("/bin/bash")
    log_path = tmp_path / "fake.log"
    archive = tmp_path / "backups" / "missing-runtime.dump"

    env = base_env(bin_dir, log_path, system_path="")
    result = run_script(
        backup_script,
        ["--container", "db", "--output", str(archive)],
        tmp_path,
        env,
    )

    assert result.returncode != 0
    assert "neither 'podman' nor 'docker' found" in result.stderr
    assert not archive.parent.exists()


# ---------------------------------------------------------------------------
# Default naming, permissions
# ---------------------------------------------------------------------------


def test_backup_default_naming_and_directory_permissions(tmp_path):
    backup_script, _ = install_scripts(tmp_path)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = install_single_word_fake(bin_dir)
    log_path = tmp_path / "fake.log"
    archive_src = make_archive_source(tmp_path, FAKE_ARCHIVE_BYTES)

    env = base_env(bin_dir, log_path, str(fake), FAKE_ARCHIVE_FILE=str(archive_src))
    result = run_script(backup_script, [], tmp_path, env)

    assert result.returncode == 0, result.stderr
    backups_dir = tmp_path / "backups"
    assert mode_bits(backups_dir) == "700"

    matches = list(backups_dir.glob("mileage-*.dump"))
    assert len(matches) == 1
    assert re.fullmatch(r"mileage-\d{8}T\d{6}Z\.dump", matches[0].name)
    assert_successful_backup(matches[0], FAKE_ARCHIVE_BYTES)


@pytest.mark.parametrize("default_name", [False, True], ids=["explicit", "same-second-default"])
@pytest.mark.parametrize("dump_exit", ["0", "3"], ids=["winner-succeeds", "winner-fails"])
def test_backup_concurrent_reservation_preserves_only_owned_outputs(
    tmp_path, default_name, dump_exit
):
    backup_script, _ = install_scripts(tmp_path)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = install_single_word_fake(bin_dir)
    if default_name:
        real_date = shutil.which("date", path=_inherited_path())
        assert real_date
        _write_executable(
            bin_dir / "date",
            "#!/usr/bin/env bash\n"
            'if [ "$*" = "-u +%Y%m%dT%H%M%SZ" ]; then\n'
            "    printf '20260927T030405Z\\n'\n"
            "else\n"
            f'    exec "{real_date}" "$@"\n'
            "fi\n",
        )

    output_dir = tmp_path / "backups"
    archive = (
        output_dir / "mileage-20260927T030405Z.dump"
        if default_name
        else output_dir / "concurrent.dump"
    )
    first_bytes = FAKE_ARCHIVE_BYTES
    second_bytes = bytes(reversed(range(256))) * 4
    first_source = make_archive_source(tmp_path, first_bytes, "first-dump.bin")
    second_source = make_archive_source(tmp_path, second_bytes, "second-dump.bin")
    first_log = tmp_path / "first.log"
    second_log = tmp_path / "second.log"
    started = tmp_path / "pg-dump-started"
    release = tmp_path / "release-pg-dump"

    first_env = base_env(
        bin_dir,
        first_log,
        str(fake),
        FAKE_ARCHIVE_FILE=str(first_source),
        FAKE_PG_DUMP_STARTED=str(started),
        FAKE_PG_DUMP_WAIT_FOR=str(release),
        FAKE_PG_DUMP_EXIT=dump_exit,
    )
    second_env = base_env(
        bin_dir,
        second_log,
        str(fake),
        FAKE_ARCHIVE_FILE=str(second_source),
    )
    first_args = [] if default_name else ["--output", str(archive)]
    second_args = [] if default_name else ["--output", str(archive)]

    first = subprocess.Popen(
        ["bash", str(backup_script), *first_args],
        cwd=tmp_path,
        env=first_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    second = None
    try:
        deadline = time.monotonic() + 10
        while not started.exists():
            if first.poll() is not None:
                stdout, stderr = first.communicate()
                raise AssertionError(f"first backup exited before pg_dump: {stdout}\n{stderr}")
            if time.monotonic() >= deadline:
                raise AssertionError("first backup did not reach pg_dump")
            time.sleep(0.01)

        second = run_script(backup_script, second_args, tmp_path, second_env)
    finally:
        release.touch()
        first_stdout, first_stderr = first.communicate(timeout=30)

    assert second is not None
    assert second.returncode != 0
    assert "already reserved" in second.stderr
    assert read_log(second_log) == []

    if dump_exit == "0":
        assert first.returncode == 0, first_stderr
        assert_successful_backup(archive, first_bytes)
        assert {path.name for path in output_dir.iterdir()} == {
            archive.name,
            f"{archive.name}.sha256",
            f"{archive.name}.manifest",
        }
    else:
        assert first.returncode != 0
        assert "pg_dump failed" in first_stderr
        _assert_no_backup_artifacts(output_dir)


@pytest.mark.parametrize("published_member", ["sidecar", "manifest", "archive"])
def test_backup_term_after_link_uses_staged_inode_as_publication_proof(
    tmp_path, published_member
):
    backup_script, _ = install_scripts(tmp_path)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = install_single_word_fake(bin_dir)
    install_signalling_ln(bin_dir)
    log_path = tmp_path / "fake.log"
    archive_src = make_archive_source(tmp_path, FAKE_ARCHIVE_BYTES)
    archive = tmp_path / "backups" / "interrupted.dump"

    env = base_env(
        bin_dir,
        log_path,
        str(fake),
        FAKE_ARCHIVE_FILE=str(archive_src),
        REAL_LN=shutil.which("ln", path=_inherited_path()),
        SIGNAL_AFTER_LINK=published_member,
    )
    result = run_script(
        backup_script,
        ["--output", str(archive)],
        tmp_path,
        env,
    )

    assert result.returncode == 143
    if published_member == "archive":
        assert_successful_backup(archive, FAKE_ARCHIVE_BYTES)
    else:
        _assert_no_backup_artifacts(archive.parent)


def test_backup_term_cleanup_preserves_replaced_foreign_member(tmp_path):
    backup_script, _ = install_scripts(tmp_path)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = install_single_word_fake(bin_dir)
    install_signalling_ln(bin_dir)
    log_path = tmp_path / "fake.log"
    archive_src = make_archive_source(tmp_path, FAKE_ARCHIVE_BYTES)
    archive = tmp_path / "backups" / "foreign.dump"

    env = base_env(
        bin_dir,
        log_path,
        str(fake),
        FAKE_ARCHIVE_FILE=str(archive_src),
        REAL_LN=shutil.which("ln", path=_inherited_path()),
        SIGNAL_AFTER_LINK="sidecar",
        REPLACE_LINK_WITH_FOREIGN="sidecar",
    )
    result = run_script(
        backup_script,
        ["--output", str(archive)],
        tmp_path,
        env,
    )

    assert result.returncode == 143
    assert not archive.exists()
    assert not archive.with_name(archive.name + ".manifest").exists()
    assert archive.with_name(archive.name + ".sha256").read_text() == "FOREIGN OUTPUT\n"
    assert {path.name for path in archive.parent.iterdir()} == {f"{archive.name}.sha256"}


@pytest.mark.parametrize("published_member", ["sidecar", "manifest", "archive"])
@pytest.mark.parametrize("directory_kind", ["directory", "symlink"])
def test_backup_term_after_directory_target_link_removes_only_own_inode(
    tmp_path, published_member, directory_kind
):
    backup_script, _ = install_scripts(tmp_path)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = install_single_word_fake(bin_dir)
    install_signalling_ln(bin_dir)
    archive_src = make_archive_source(tmp_path, FAKE_ARCHIVE_BYTES)
    archive = tmp_path / "backups" / "directory-race.dump"
    final = {
        "sidecar": archive.with_name(f"{archive.name}.sha256"),
        "manifest": archive.with_name(f"{archive.name}.manifest"),
        "archive": archive,
    }[published_member]
    foreign_dir = tmp_path / "foreign-directory"
    if directory_kind == "symlink":
        foreign_dir.mkdir()
        (foreign_dir / "preserve-me").write_text("FOREIGN OUTPUT\n")
    env = base_env(
        bin_dir,
        tmp_path / "fake.log",
        str(fake),
        FAKE_ARCHIVE_FILE=str(archive_src),
        REAL_LN=shutil.which("ln", path=_inherited_path()),
        RACE_DIRECTORY_AT_LINK=published_member,
        RACE_DIRECTORY_KIND=directory_kind,
        FOREIGN_DIRECTORY=str(foreign_dir),
        SIGNAL_AFTER_LINK=published_member,
    )

    result = run_script(backup_script, ["--output", str(archive)], tmp_path, env)

    assert result.returncode == 143, result.stderr
    assert final.is_symlink() == (directory_kind == "symlink")
    assert final.is_dir()
    assert {p.name for p in final.iterdir()} == {"preserve-me"}
    assert (final / "preserve-me").read_text() == "FOREIGN OUTPUT\n"
    assert {p.name for p in archive.parent.iterdir()} == {final.name}


def test_backup_does_not_delete_an_existing_reservation(tmp_path):
    backup_script, _ = install_scripts(tmp_path)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = install_single_word_fake(bin_dir)
    log_path = tmp_path / "fake.log"
    archive = tmp_path / "backups" / "reserved.dump"
    archive.parent.mkdir()
    reservation_input = f"{archive.parent.resolve()}/{archive.name}\n"
    cksum = subprocess.run(
        ["cksum"], input=reservation_input, capture_output=True, text=True, check=True
    ).stdout.split()
    reservation = archive.parent / f".odograph-backup-{cksum[0]}-{cksum[1]}.lock"
    reservation.mkdir()
    marker = reservation / "preserve-me"
    marker.write_text("existing reservation owner data\n")

    env = base_env(bin_dir, log_path, str(fake))
    result = run_script(
        backup_script,
        ["--output", str(archive)],
        tmp_path,
        env,
    )

    assert result.returncode != 0
    assert "already reserved" in result.stderr
    assert marker.read_text() == "existing reservation owner data\n"
    assert read_log(log_path) == []


def test_backup_bare_filename_output_skips_directory_chmod(tmp_path):
    # Deliberate deviation: chmod 700 on "." would lock the whole install
    # checkout, not just the backup, so a bare --output filename skips it.
    backup_script, _ = install_scripts(tmp_path)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = install_single_word_fake(bin_dir)
    log_path = tmp_path / "fake.log"
    archive_src = make_archive_source(tmp_path, FAKE_ARCHIVE_BYTES)

    mode_before = mode_bits(tmp_path)
    env = base_env(bin_dir, log_path, str(fake), FAKE_ARCHIVE_FILE=str(archive_src))
    result = run_script(backup_script, ["--output", "bare.dump"], tmp_path, env)

    assert result.returncode == 0, result.stderr
    assert mode_bits(tmp_path) == mode_before
    assert_successful_backup(tmp_path / "bare.dump", FAKE_ARCHIVE_BYTES)


def test_backup_output_starting_with_dash_keeps_the_requested_path(tmp_path):
    backup_script, _ = install_scripts(tmp_path)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = install_single_word_fake(bin_dir)
    log_path = tmp_path / "fake.log"
    archive_src = make_archive_source(tmp_path, FAKE_ARCHIVE_BYTES)
    archive = tmp_path / "-bare.dump"

    env = base_env(bin_dir, log_path, str(fake), FAKE_ARCHIVE_FILE=str(archive_src))
    result = run_script(backup_script, ["--output", "-bare.dump"], tmp_path, env)

    assert result.returncode == 0, result.stderr
    assert "Backup complete: -bare.dump" in result.stdout
    assert_successful_backup(archive, FAKE_ARCHIVE_BYTES)


# ---------------------------------------------------------------------------
# Overwrite refusal
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("preexisting_member", ["archive", "sidecar", "manifest"])
def test_backup_refuses_to_overwrite_existing_member(tmp_path, preexisting_member):
    backup_script, _ = install_scripts(tmp_path)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = install_single_word_fake(bin_dir)
    log_path = tmp_path / "fake.log"
    archive_src = make_archive_source(tmp_path, FAKE_ARCHIVE_BYTES)

    out_dir = tmp_path / "existing_backups"
    out_dir.mkdir()
    archive = out_dir / "mileage-20260101T000000Z.dump"
    sidecar = archive.with_name(archive.name + ".sha256")
    manifest = archive.with_name(archive.name + ".manifest")
    members = {"archive": archive, "sidecar": sidecar, "manifest": manifest}
    members[preexisting_member].write_text("PREEXISTING")

    env = base_env(bin_dir, log_path, str(fake), FAKE_ARCHIVE_FILE=str(archive_src))
    result = run_script(backup_script, ["--output", str(archive)], tmp_path, env)

    assert result.returncode != 0
    assert members[preexisting_member].read_text() == "PREEXISTING"
    for name, path in members.items():
        if name != preexisting_member:
            assert not path.exists()
    assert read_log(log_path) == []  # refused before any compose invocation


# ---------------------------------------------------------------------------
# pg_dump / pg_restore --list failure, atomic publication
# ---------------------------------------------------------------------------


def _assert_no_backup_artifacts(out_dir: Path):
    assert not out_dir.exists() or list(out_dir.iterdir()) == []


def test_backup_pg_dump_failure_publishes_nothing(tmp_path):
    backup_script, _ = install_scripts(tmp_path)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = install_single_word_fake(bin_dir)
    log_path = tmp_path / "fake.log"

    env = base_env(bin_dir, log_path, str(fake), FAKE_PG_DUMP_EXIT="3")
    result = run_script(backup_script, [], tmp_path, env)

    assert result.returncode != 0
    _assert_no_backup_artifacts(tmp_path / "backups")


def test_backup_pg_dump_excludes_postgis_reference_schemas(tmp_path):
    # These three schemas are provisioned by the postgis/postgis image's own
    # init scripts on every fresh database, so pg_dump's bare CREATE SCHEMA
    # entries for them collide on restore; excluding them at dump time is
    # the fix. Pinned as a denylist of exactly these three, not a
    # public-only allowlist, so a future application schema stays included.
    backup_script, _ = install_scripts(tmp_path)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = install_single_word_fake(bin_dir)
    log_path = tmp_path / "fake.log"
    archive_src = make_archive_source(tmp_path, FAKE_ARCHIVE_BYTES)

    env = base_env(bin_dir, log_path, str(fake), FAKE_ARCHIVE_FILE=str(archive_src))
    result = run_script(backup_script, [], tmp_path, env)

    assert result.returncode == 0, result.stderr
    execs = exec_lines(log_path)
    dump_calls = [line for line in execs if "pg_dump" in line]
    assert len(dump_calls) == 1
    assert dump_calls[0] == (
        "exec -T db pg_dump -U mileage -d mileage --format=custom "
        "--exclude-schema=tiger --exclude-schema=tiger_data --exclude-schema=topology"
    )


def test_backup_pg_restore_list_validation_failure_publishes_nothing(tmp_path):
    backup_script, _ = install_scripts(tmp_path)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = install_single_word_fake(bin_dir)
    log_path = tmp_path / "fake.log"
    archive_src = make_archive_source(tmp_path, FAKE_ARCHIVE_BYTES)

    env = base_env(
        bin_dir, log_path, str(fake),
        FAKE_ARCHIVE_FILE=str(archive_src), FAKE_PG_RESTORE_LIST_EXIT="5",
    )
    result = run_script(backup_script, [], tmp_path, env)

    assert result.returncode != 0
    backups_dir = tmp_path / "backups"
    # Directory may exist (created before the dump ran) but must contain no
    # archive, sidecar, manifest, or leftover temp file.
    if backups_dir.exists():
        assert list(backups_dir.iterdir()) == []
    matches = list(tmp_path.glob("**/mileage-*.dump"))
    assert matches == []


# ---------------------------------------------------------------------------
# Success content: sidecar, manifest, byte-exact archive
# ---------------------------------------------------------------------------


def test_backup_success_content_is_exact(tmp_path):
    backup_script, _ = install_scripts(tmp_path)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = install_single_word_fake(bin_dir)
    log_path = tmp_path / "fake.log"
    archive_src = make_archive_source(tmp_path, FAKE_ARCHIVE_BYTES)

    env = base_env(
        bin_dir, log_path, str(fake),
        FAKE_ARCHIVE_FILE=str(archive_src),
        FAKE_SCHEMA_VERSION="9",
        FAKE_SERVER_VERSION="16.4",
        FAKE_POSTGIS_VERSION="3.4.2",
    )
    result = run_script(backup_script, [], tmp_path, env)

    assert result.returncode == 0, result.stderr
    match = re.search(r"backups/mileage-\d{8}T\d{6}Z\.dump", result.stdout)
    assert match
    manifest_data = assert_successful_backup(tmp_path / match.group(0), FAKE_ARCHIVE_BYTES)

    assert manifest_data["schema_version"] == "9"
    assert manifest_data["postgres_version"] == "16.4"
    assert manifest_data["postgis_version"] == "3.4.2"
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", manifest_data["created_utc"])

    manifest_text = (tmp_path / (match.group(0) + ".manifest")).read_text()
    assert "PASSWORD" not in manifest_text.upper()


# ---------------------------------------------------------------------------
# Missing schema_migrations records schema_version=0
# ---------------------------------------------------------------------------


def test_backup_missing_schema_migrations_records_zero(tmp_path):
    backup_script, _ = install_scripts(tmp_path)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = install_single_word_fake(bin_dir)
    log_path = tmp_path / "fake.log"
    archive_src = make_archive_source(tmp_path, FAKE_ARCHIVE_BYTES)

    env = base_env(
        bin_dir, log_path, str(fake),
        FAKE_ARCHIVE_FILE=str(archive_src), FAKE_SCHEMA_QUERY_EXIT="1",
    )
    result = run_script(backup_script, [], tmp_path, env)

    assert result.returncode == 0, result.stderr
    match = re.search(r"backups/mileage-\d{8}T\d{6}Z\.dump", result.stdout)
    assert match
    manifest_data = assert_successful_backup(tmp_path / match.group(0), FAKE_ARCHIVE_BYTES)
    assert manifest_data["schema_version"] == "0"


# ---------------------------------------------------------------------------
# Redaction
# ---------------------------------------------------------------------------


def test_backup_never_emits_secrets(tmp_path):
    backup_script, _ = install_scripts(tmp_path)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = install_single_word_fake(bin_dir)
    log_path = tmp_path / "fake.log"
    archive_src = make_archive_source(tmp_path, FAKE_ARCHIVE_BYTES)
    (tmp_path / ".env").write_text("POSTGRES_PASSWORD=env-file-secret-xyz\nINGEST_PASSWORD=other-secret\n")

    env = base_env(
        bin_dir, log_path, str(fake),
        FAKE_ARCHIVE_FILE=str(archive_src),
        POSTGRES_PASSWORD="super-secret-password-123",
        FAKE_SECRET_VALUE="another-fake-secret-456",
    )
    result = run_script(backup_script, [], tmp_path, env)

    assert result.returncode == 0, result.stderr
    combined = result.stdout + result.stderr
    assert "super-secret-password-123" not in combined
    assert "another-fake-secret-456" not in combined
    assert "env-file-secret-xyz" not in combined
    assert "other-secret" not in combined


# ---------------------------------------------------------------------------
# Every exec invocation uses -T
# ---------------------------------------------------------------------------


def test_backup_every_exec_invocation_uses_dash_T(tmp_path):
    backup_script, _ = install_scripts(tmp_path)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = install_single_word_fake(bin_dir)
    log_path = tmp_path / "fake.log"
    archive_src = make_archive_source(tmp_path, FAKE_ARCHIVE_BYTES)

    env = base_env(bin_dir, log_path, str(fake), FAKE_ARCHIVE_FILE=str(archive_src))
    result = run_script(backup_script, [], tmp_path, env)

    assert result.returncode == 0, result.stderr
    execs = exec_lines(log_path)
    assert execs
    for line in execs:
        assert " -T " in f" {line} "


# ===========================================================================
# Restore script
# ===========================================================================


def restore_env(bin_dir: Path, log_path: Path, **overrides: str) -> dict:
    fake = install_podman_compose_fake(bin_dir)
    return base_env(bin_dir, log_path, str(fake), **overrides)


def test_backup_refuses_account_scoped_identity_before_dump(tmp_path):
    backup_script, _ = install_scripts(tmp_path)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log_path = tmp_path / "fake.log"
    archive = tmp_path / "backups" / "restricted.dump"
    env = restore_env(bin_dir, log_path, FAKE_BACKUP_PRIVILEGE="refused")

    result = run_script(backup_script, ["--output", str(archive)], tmp_path, env)

    assert result.returncode != 0
    assert "full-instance" in result.stderr
    assert not any("pg_dump" in line for line in read_log(log_path))
    _assert_no_backup_artifacts(archive.parent)


LEDGER_TOC = "2; 0 0 TABLE public schema_migrations mileage\n3; 0 0 TABLE DATA public schema_migrations mileage"
SERVICE_SCHEMA = "1; 0 0 SCHEMA - odograph_service mileage\n"
STATE_TABLE, METADATA_TABLE = (
    f"{number}; 1259 1 TABLE odograph_service {name} odograph_migrate\n"
    for number, name in ((8, "managed_role_state"), (9, "recovery_metadata")))
OWNED_TOC = SERVICE_SCHEMA + STATE_TABLE + METADATA_TABLE + LEDGER_TOC
# What an image from before the schema policy, any 1.x release, answers.
V1_IMAGE = {"FAKE_POLICY_ANSWER": "odograph-schema-policy none end"}


def test_restore_owned_archive_rebuilds_roles_around_transaction(tmp_path):
    _, restore_script = install_scripts(tmp_path)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log_path = tmp_path / "fake.log"
    archive, _ = write_archive_with_sidecar(tmp_path / "d", "owned.dump", FAKE_ARCHIVE_BYTES)
    env = restore_env(bin_dir, log_path, FAKE_TOC_CONTENT=OWNED_TOC, FAKE_SCHEMA_VERSION="52")

    result = run_script(restore_script, [str(archive)], tmp_path, env)

    assert result.returncode == 0, result.stderr
    log = read_log(log_path)
    ordered = [
        "--data-only",
        "odograph-schema-policy",
        "run --rm --no-deps -T app python -m app.application_roles prepare-restore",
        "--single-transaction",
        "run --rm --no-deps -T app python -m app.application_roles finalize-restore",
        "odograph-signed-out",
        "ANALYZE;",
    ]
    positions = [next(i for i, line in enumerate(log) if marker in line) for marker in ordered]
    assert positions == sorted(positions)
    assert "Restored schema version: 52" in result.stdout


@pytest.mark.parametrize("stage", ["prepare", "finalize"])
def test_restore_owned_archive_security_failure_stops_before_next_stage(tmp_path, stage):
    _, restore_script = install_scripts(tmp_path)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log_path = tmp_path / "fake.log"
    archive, _ = write_archive_with_sidecar(tmp_path / "d", "owned.dump", FAKE_ARCHIVE_BYTES)
    env = restore_env(
        bin_dir, log_path, FAKE_TOC_CONTENT=OWNED_TOC,
        **{f"FAKE_{stage.upper()}_RESTORE_EXIT": "7"},
    )

    result = run_script(restore_script, [str(archive)], tmp_path, env)

    assert result.returncode != 0
    log = read_log(log_path)
    assert not any("ANALYZE" in line for line in log)
    if stage == "prepare":
        assert "no archive SQL was applied" in result.stderr
        assert not any("--single-transaction" in line for line in log)
        assert not any("finalize-restore" in line for line in log)
    else:
        assert "data restored" in result.stderr
        assert "Keep the app stopped" in result.stderr
        assert any("--single-transaction" in line for line in log)


def test_restore_owned_archive_verify_only_never_prepares_roles(tmp_path):
    _, restore_script = install_scripts(tmp_path)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log_path = tmp_path / "fake.log"
    archive, _ = write_archive_with_sidecar(tmp_path / "d", "owned.dump", FAKE_ARCHIVE_BYTES)
    env = restore_env(bin_dir, log_path, FAKE_TOC_CONTENT=OWNED_TOC)

    result = run_script(restore_script, ["--verify-only", str(archive)], tmp_path, env)

    assert result.returncode == 0, result.stderr
    assert not any(line.startswith("run ") for line in read_log(log_path))


# ---------------------------------------------------------------------------
# --verify-only
# ---------------------------------------------------------------------------


def test_restore_verify_only_valid_archive_passes_without_dash_d(tmp_path):
    _, restore_script = install_scripts(tmp_path)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log_path = tmp_path / "fake.log"
    archive, _ = write_archive_with_sidecar(tmp_path / "d", "mileage-x.dump", FAKE_ARCHIVE_BYTES)

    env = restore_env(bin_dir, log_path)
    result = run_script(restore_script, ["--verify-only", str(archive)], tmp_path, env)

    assert result.returncode == 0, result.stderr
    execs = exec_lines(log_path)
    assert execs
    for line in execs:
        tokens = line.split()
        assert "-d" not in tokens
    assert any("pg_restore" in line and "--list" in line for line in execs)


def test_restore_verify_only_tampered_archive_fails_before_any_compose_call(tmp_path):
    _, restore_script = install_scripts(tmp_path)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log_path = tmp_path / "fake.log"
    archive, _ = write_archive_with_sidecar(tmp_path / "d", "mileage-x.dump", FAKE_ARCHIVE_BYTES)
    # Flip one byte after the sidecar was computed.
    data = bytearray(archive.read_bytes())
    data[0] ^= 0xFF
    archive.write_bytes(bytes(data))

    env = restore_env(bin_dir, log_path)
    result = run_script(restore_script, ["--verify-only", str(archive)], tmp_path, env)

    assert result.returncode != 0
    assert "checksum" in (result.stdout + result.stderr).lower()
    assert read_log(log_path) == []


def test_restore_verify_only_missing_sidecar_fails_clearly(tmp_path):
    _, restore_script = install_scripts(tmp_path)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log_path = tmp_path / "fake.log"
    archive = tmp_path / "d" / "mileage-x.dump"
    archive.parent.mkdir()
    archive.write_bytes(FAKE_ARCHIVE_BYTES)

    env = restore_env(bin_dir, log_path)
    result = run_script(restore_script, ["--verify-only", str(archive)], tmp_path, env)

    assert result.returncode != 0
    assert "sha256" in result.stderr or "sidecar" in result.stderr
    assert read_log(log_path) == []


# ---------------------------------------------------------------------------
# --skip-checksum semantics
# ---------------------------------------------------------------------------


def test_restore_skip_checksum_with_verify_only_is_rejected(tmp_path):
    _, restore_script = install_scripts(tmp_path)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log_path = tmp_path / "fake.log"
    archive, _ = write_archive_with_sidecar(tmp_path / "d", "mileage-x.dump", FAKE_ARCHIVE_BYTES)

    env = restore_env(bin_dir, log_path)
    result = run_script(restore_script, ["--skip-checksum", "--verify-only", str(archive)], tmp_path, env)

    assert result.returncode != 0
    assert "not valid" in result.stderr
    assert read_log(log_path) == []


def test_restore_skip_checksum_alone_skips_checksum_but_validates_structure(tmp_path):
    _, restore_script = install_scripts(tmp_path)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log_path = tmp_path / "fake.log"
    archive = tmp_path / "d" / "mileage-x.dump"
    archive.parent.mkdir()
    archive.write_bytes(FAKE_ARCHIVE_BYTES)
    # Deliberately no sidecar: if checksum were checked, this would fail
    # with a "sidecar not found" error instead of proceeding.

    env = restore_env(bin_dir, log_path, FAKE_SCHEMA_VERSION="4")
    result = run_script(restore_script, ["--skip-checksum", str(archive)], tmp_path, env)

    assert result.returncode == 0, result.stderr
    assert "WARNING" in result.stderr
    assert "skip-checksum" in result.stderr
    execs = exec_lines(log_path)
    assert any("pg_restore" in line and "--list" in line for line in execs)
    assert any("pg_restore" in line and "--single-transaction" in line for line in execs)


# ---------------------------------------------------------------------------
# Corrupt archive refused before any pg_restore -d call
# ---------------------------------------------------------------------------


def test_restore_corrupt_archive_refused_before_pg_restore_dash_d(tmp_path):
    _, restore_script = install_scripts(tmp_path)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log_path = tmp_path / "fake.log"
    archive, _ = write_archive_with_sidecar(tmp_path / "d", "mileage-x.dump", FAKE_ARCHIVE_BYTES)

    env = restore_env(bin_dir, log_path, FAKE_PG_RESTORE_LIST_EXIT="7")
    result = run_script(restore_script, [str(archive)], tmp_path, env)

    assert result.returncode != 0
    execs = exec_lines(log_path)
    assert any("pg_restore" in line and "--list" in line for line in execs)
    assert not any("pg_restore" in line and "--single-transaction" in line for line in execs)


# ---------------------------------------------------------------------------
# Running-app refusal
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "app_listing",
    [
        "project-app-1|running|app|app",
        "custom-container-name|running|app|app",
    ],
)
def test_restore_refuses_when_app_is_running(tmp_path, app_listing):
    _, restore_script = install_scripts(tmp_path)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log_path = tmp_path / "fake.log"
    archive, _ = write_archive_with_sidecar(tmp_path / "d", "mileage-x.dump", FAKE_ARCHIVE_BYTES)

    env = restore_env(
        bin_dir,
        log_path,
        FAKE_PS_OUTPUT=f"project-db-1|running|db|db\n{app_listing}",
    )
    result = run_script(restore_script, [str(archive)], tmp_path, env)

    assert result.returncode != 0
    assert "app service appears to be running" in result.stderr
    execs = exec_lines(log_path)
    pg_isready_calls = [line for line in execs if "pg_isready" in line]
    assert pg_isready_calls == [
        "exec -T db pg_isready -h 127.0.0.1 -p 5432 -U mileage -d mileage"
    ]
    assert any(line.startswith("ps --format ") for line in read_log(log_path))
    assert not any("psql" in line for line in execs)
    assert not any("pg_restore" in line for line in execs)


@pytest.mark.parametrize(
    ("ps_exit", "ps_output", "expected_error"),
    [
        ("17", "project-app-1|exited|app|app", "podman-compose ps failed"),
        ("0", "db-container|running|db|db\nproject-app-1 image command app Exited (0)", "structured container state"),
        ("0", "db-container|running|db|db\nproject-app-1|paused|app|app", "structured container state"),
        ("0", "db-container|running|db|db\nproject-app-1|restarting|app|app", "structured container state"),
        ("0", "db-container|running|db|db\nproject-app-1|paused|app|app|Exited", "structured container state"),
        ("0", "db-container|running|db|db\ncontainer Exited command|paused|app|app", "structured container state"),
        ("0", "db-container|not-a-state|db|db", "structured container state"),
        ("0", "db-container|running|db|db\nproject-app-1|running|app|app", "appears to be running"),
        ("0", "", "structured container state"),
    ],
    ids=[
        "command-failure",
        "malformed-status",
        "paused",
        "restarting",
        "extra-field",
        "conflicting-row-text",
        "unknown-db-state",
        "running",
        "empty-listing",
    ],
)
def test_restore_podman_structured_status_fails_before_sql(
    tmp_path, ps_exit, ps_output, expected_error
):
    _, restore_script = install_scripts(tmp_path)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    compose_cmd = str(install_podman_compose_fake(bin_dir))
    log_path = tmp_path / "fake.log"
    archive, _ = write_archive_with_sidecar(
        tmp_path / "d", "mileage-x.dump", FAKE_ARCHIVE_BYTES
    )

    env = base_env(
        bin_dir,
        log_path,
        compose_cmd=compose_cmd,
        FAKE_PS_EXIT=ps_exit,
        FAKE_PS_OUTPUT=ps_output,
    )
    result = run_script(restore_script, [str(archive)], tmp_path, env)

    assert result.returncode != 0
    assert expected_error in result.stderr
    log = read_log(log_path)
    assert any(line.startswith("ps ") for line in log)
    assert not any("psql" in line for line in exec_lines(log_path))
    assert not any("pg_restore" in line for line in exec_lines(log_path))


@pytest.mark.parametrize(
    "app_listing",
    [
        "db-container|running|db|db\ncustom-app-container|exited|app|app",
        "db-container|running|db|db",
    ],
    ids=["stopped-app", "db-only-target"],
)
def test_restore_accepts_stopped_or_absent_podman_app(tmp_path, app_listing):
    _, restore_script = install_scripts(tmp_path)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    compose_cmd = str(install_podman_compose_fake(bin_dir))
    log_path = tmp_path / "fake.log"
    archive, _ = write_archive_with_sidecar(
        tmp_path / "d", "mileage-x.dump", FAKE_ARCHIVE_BYTES
    )
    env = base_env(
        bin_dir,
        log_path,
        compose_cmd=compose_cmd,
        FAKE_PS_OUTPUT=app_listing,
    )

    result = run_script(restore_script, [str(archive)], tmp_path, env)

    assert result.returncode == 0, result.stderr
    log = read_log(log_path)
    assert any(line.startswith("ps ") for line in log)
    assert any("--single-transaction" in line for line in exec_lines(log_path))


def _podman_restore(tmp_path, ps_output):
    _, restore_script = install_scripts(tmp_path)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    compose_cmd = str(install_podman_compose_fake(bin_dir))
    log_path = tmp_path / "fake.log"
    archive, _ = write_archive_with_sidecar(
        tmp_path / "d", "mileage-x.dump", FAKE_ARCHIVE_BYTES
    )
    env = base_env(bin_dir, log_path, compose_cmd=compose_cmd, FAKE_PS_OUTPUT=ps_output)
    result = run_script(restore_script, [str(archive)], tmp_path, env)
    return result, log_path


# podman-compose 1.3.0 and 1.4.0 set only com.docker.compose.service.
@pytest.mark.parametrize(
    "ps_output",
    [
        "db-container|running||db",
        "db-container|running||db\ncustom-app|exited||app",
        "db-container|running||db\ncustom-app|created||app",
        "db-container|running||db\ncustom-app|configured||app",
        "db-container|running||db\ncustom-app|stopped||app",
    ],
    ids=["db-only", "exited-app", "created-app", "configured-app", "stopped-app"],
)
def test_restore_accepts_podman_docker_label_only(tmp_path, ps_output):
    result, log_path = _podman_restore(tmp_path, ps_output)

    assert result.returncode == 0, result.stderr
    assert any("--single-transaction" in line for line in exec_lines(log_path))


def test_restore_accepts_podman_label_only(tmp_path):
    result, log_path = _podman_restore(
        tmp_path, "db-container|running|db|\ncustom-app|exited|app|"
    )

    assert result.returncode == 0, result.stderr
    assert any("--single-transaction" in line for line in exec_lines(log_path))


@pytest.mark.parametrize(
    ("ps_output", "expected_error"),
    [
        ("db-container|running||db\ncustom-app|running||app", "appears to be running"),
        ("db-container|running||db\ncustom-app|paused||app", "structured container state"),
        ("db-container|running||db\ncustom-app|restarting||app", "structured container state"),
        ("db-container|running||db\ncustom-app|not-a-state||app", "structured container state"),
    ],
    ids=["running", "paused", "restarting", "unknown-state"],
)
def test_restore_refuses_podman_docker_label_only_app(tmp_path, ps_output, expected_error):
    result, log_path = _podman_restore(tmp_path, ps_output)

    assert result.returncode != 0
    assert expected_error in result.stderr
    assert not any("psql" in line for line in exec_lines(log_path))
    assert not any("pg_restore" in line for line in exec_lines(log_path))


@pytest.mark.parametrize(
    "ps_output",
    [
        "db-container|running||\ncustom-app|exited||",
        "db-container|running|db|db\ncustom-app|exited||",
        "db-container|running|db|db\ncustom-app|exited|app|other",
        "db-container|running|db|db\ncustom-app|exited|app|app|extra",
        "db-container|running|db|db\ncustom-app|exited|app",
        "db-container|running|db|db\ncustom-app|exited|ap p|",
        "db-container|running|db|db\ncustom-app|exited||ap p",
        "db-container|running|db|db\ncustom-app|exited|ap$p|ap$p",
        "db-container|running|db|db\ncustom-app|exited||ap$p",
    ],
    ids=[
        "both-empty",
        "app-both-empty",
        "labels-differ",
        "fifth-field",
        "missing-field",
        "bad-podman-label",
        "bad-docker-label",
        "bad-both-labels-symbol",
        "bad-docker-label-symbol",
    ],
)
def test_restore_podman_service_labels_fail_closed(tmp_path, ps_output):
    result, log_path = _podman_restore(tmp_path, ps_output)

    assert result.returncode != 0
    assert "structured container state" in result.stderr
    assert not any("psql" in line for line in exec_lines(log_path))
    assert not any("pg_restore" in line for line in exec_lines(log_path))


def test_restore_podman_ps_requests_both_service_labels(tmp_path):
    result, log_path = _podman_restore(tmp_path, "db-container|running|db|db")

    assert result.returncode == 0, result.stderr
    ps_lines = [line for line in read_log(log_path) if line.startswith("ps ")]
    assert ps_lines
    assert any(
        "io.podman.compose.service" in line and "com.docker.compose.service" in line
        for line in ps_lines
    )


def test_restore_podman_default_fake_rows_use_both_labels(tmp_path):
    # Default fake rows (no FAKE_PS_OUTPUT) carry both labels, 1.6.0 style.
    _, restore_script = install_scripts(tmp_path)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log_path = tmp_path / "fake.log"
    archive, _ = write_archive_with_sidecar(
        tmp_path / "d", "mileage-x.dump", FAKE_ARCHIVE_BYTES
    )
    env = restore_env(bin_dir, log_path, FAKE_APP_STATE="running")

    result = run_script(restore_script, [str(archive)], tmp_path, env)

    assert result.returncode != 0
    assert "app service appears to be running" in result.stderr


@pytest.mark.parametrize(
    ("overrides", "expected_error"),
    [
        ({"FAKE_CONFIG_EXIT": "17"}, "docker compose config failed"),
        ({"FAKE_COMPOSE_SERVICES": "db app"}, "structured container state"),
        ({"FAKE_PS_EXIT": "17"}, "docker compose ps failed"),
        ({"FAKE_PS_OUTPUT": "Exited (0)"}, "structured container state"),
        ({"FAKE_INSPECT_EXIT": "17"}, "structured container state"),
        ({"FAKE_INSPECT_OUTPUT": "Exited (0)"}, "structured container state"),
        ({"FAKE_INSPECT_STATUS": "paused"}, "structured container state"),
        ({"FAKE_INSPECT_STATUS": "restarting"}, "structured container state"),
        ({"FAKE_INSPECT_STATUS": "unknown"}, "structured container state"),
        ({"FAKE_INSPECT_STATUS": "running"}, "app service appears to be running"),
    ],
    ids=[
        "config-failure",
        "malformed-config",
        "ps-failure",
        "malformed-ids",
        "inspect-failure",
        "malformed-inspect",
        "paused",
        "restarting",
        "unknown-state",
        "running",
    ],
)
def test_restore_docker_inspect_state_fails_closed(tmp_path, overrides, expected_error):
    _, restore_script = install_scripts(tmp_path)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    install_docker_fake(bin_dir)
    log_path = tmp_path / "fake.log"
    archive, _ = write_archive_with_sidecar(
        tmp_path / "d", "mileage-x.dump", FAKE_ARCHIVE_BYTES
    )
    env = base_env(
        bin_dir,
        log_path,
        compose_cmd="docker compose",
        **overrides,
    )

    result = run_script(restore_script, [str(archive)], tmp_path, env)

    assert result.returncode != 0
    assert expected_error in result.stderr
    assert not any("psql" in line for line in exec_lines(log_path))
    assert not any("pg_restore" in line for line in exec_lines(log_path))


@pytest.mark.parametrize(
    ("frontend", "overrides"),
    [
        ("docker", {"FAKE_COMPOSE_SERVICES": "db"}),
        ("docker", {"FAKE_PS_OUTPUT": ""}),
        ("docker", {"FAKE_INSPECT_STATUS": "exited"}),
        ("podman-compose", {"FAKE_PS_OUTPUT": "db-container|running|db|db"}),
        ("podman-compose", {"FAKE_PS_OUTPUT": "db-container|running|db|db\ncustom-app|exited|app|app"}),
    ],
    ids=["docker-db-only", "docker-uncreated-app", "docker-stopped-app", "podman-db-only", "podman-stopped-app"],
)
def test_restore_accepts_db_only_or_known_stopped_target(tmp_path, frontend, overrides):
    _, restore_script = install_scripts(tmp_path)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    if frontend == "docker":
        install_docker_fake(bin_dir)
        compose_cmd = "docker compose"
    else:
        compose_cmd = str(install_podman_compose_fake(bin_dir))
    log_path = tmp_path / "fake.log"
    archive, _ = write_archive_with_sidecar(
        tmp_path / "d", "mileage-x.dump", FAKE_ARCHIVE_BYTES
    )
    env = base_env(bin_dir, log_path, compose_cmd=compose_cmd, **overrides)

    result = run_script(restore_script, [str(archive)], tmp_path, env)

    assert result.returncode == 0, result.stderr
    assert any("--single-transaction" in line for line in exec_lines(log_path))


# ---------------------------------------------------------------------------
# Non-empty-target refusal / extension exemption
# ---------------------------------------------------------------------------


def test_restore_refuses_non_empty_target(tmp_path):
    _, restore_script = install_scripts(tmp_path)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log_path = tmp_path / "fake.log"
    archive, _ = write_archive_with_sidecar(tmp_path / "d", "mileage-x.dump", FAKE_ARCHIVE_BYTES)

    env = restore_env(bin_dir, log_path, FAKE_EMPTY_TARGET_RESULT="found: schema_migrations")
    result = run_script(restore_script, [str(archive)], tmp_path, env)

    assert result.returncode != 0
    assert "schema_migrations" in result.stderr
    assert "fresh" in result.stderr.lower()
    execs = exec_lines(log_path)
    assert not any("pg_restore" in line and "--single-transaction" in line for line in execs)


def test_restore_proceeds_when_target_is_empty(tmp_path):
    _, restore_script = install_scripts(tmp_path)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log_path = tmp_path / "fake.log"
    archive, _ = write_archive_with_sidecar(tmp_path / "d", "mileage-x.dump", FAKE_ARCHIVE_BYTES)

    env = restore_env(bin_dir, log_path)
    result = run_script(restore_script, [str(archive)], tmp_path, env)

    assert result.returncode == 0, result.stderr
    execs = exec_lines(log_path)
    assert any("pg_restore" in line and "--single-transaction" in line for line in execs)


def test_restore_empty_target_sql_exempts_extension_owned_relations():
    text = RESTORE_SCRIPT.read_text()
    assert "deptype = 'e'" in text


# ---------------------------------------------------------------------------
# Successful restore: exact flags, byte-exact stdin, ANALYZE,
# reported schema version, manifest mismatch warning without failing
# ---------------------------------------------------------------------------


def test_restore_success_exact_flags_and_manifest_mismatch_warning(tmp_path):
    _, restore_script = install_scripts(tmp_path)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log_path = tmp_path / "fake.log"
    archive, _ = write_archive_with_sidecar(tmp_path / "d", "mileage-x.dump", FAKE_ARCHIVE_BYTES)
    manifest = archive.with_name(archive.name + ".manifest")
    manifest.write_text("schema_version=8\narchive=mileage-x.dump\n")
    load_capture = tmp_path / "load_stdin_capture.bin"

    env = restore_env(
        bin_dir, log_path,
        FAKE_ARCHIVE_VERSION="7",
        FAKE_IMAGE_VERSION="52",
        FAKE_SCHEMA_VERSION="7",
        **V1_IMAGE,
        FAKE_STDIN_CAPTURE_RESTORE=str(load_capture),
    )
    result = run_script(restore_script, [str(archive)], tmp_path, env)

    assert result.returncode == 0, result.stderr

    execs = exec_lines(log_path)
    load_calls = [line for line in execs if "--single-transaction" in line]
    assert load_calls == [
        "exec -T db pg_restore --username=mileage --dbname=mileage --single-transaction "
        "--exit-on-error --no-owner --no-privileges"
    ]
    assert load_capture.read_bytes() == FAKE_ARCHIVE_BYTES
    assert not any("--file=-" in line and "--data-only" not in line for line in execs)

    analyze_calls = [line for line in execs if "ANALYZE" in line]
    assert len(analyze_calls) == 1
    assert "-v ON_ERROR_STOP=1" in analyze_calls[0]
    assert execs.index(analyze_calls[0]) > execs.index(load_calls[0])

    assert "Restored schema version: 7" in result.stdout
    assert "manifest schema_version (8) does not match the archive's schema_version (7)" in result.stderr


def test_restore_missing_schema_migrations_after_restore_is_warning_not_failure(tmp_path):
    # Deliberate deviation: the restore already committed by this point, so
    # a missing ledger is reported, not treated as a rollback-worthy failure.
    _, restore_script = install_scripts(tmp_path)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log_path = tmp_path / "fake.log"
    archive, _ = write_archive_with_sidecar(tmp_path / "d", "mileage-x.dump", FAKE_ARCHIVE_BYTES)

    env = restore_env(bin_dir, log_path, FAKE_SCHEMA_QUERY_EXIT="1")
    result = run_script(restore_script, [str(archive)], tmp_path, env)

    assert result.returncode == 0, result.stderr
    assert "WARNING: schema_migrations is missing after restore" in result.stderr
    assert "Restored schema version: 0" in result.stdout


def _restore_case(tmp_path: Path, *, tools: dict[str, str] | None = None, **overrides: str):
    """One restore of an owned archive; returns the result, log and temp dir."""
    _, restore_script = install_scripts(tmp_path)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _write_executable(bin_dir / "sleep", "#!/bin/sh\nexit 0")
    log_path = tmp_path / "fake.log"
    archive, _ = write_archive_with_sidecar(tmp_path / "d", "mileage-x.dump", FAKE_ARCHIVE_BYTES)
    temp_dir = tmp_path / "restore-temp"
    temp_dir.mkdir()
    env = restore_env(
        bin_dir, log_path, **{"FAKE_TOC_CONTENT": OWNED_TOC, "TMPDIR": str(temp_dir), **overrides}
    )
    for name, content in (tools or {}).items():
        _write_executable(bin_dir / name, content)
    result = run_script(restore_script, [str(archive)], tmp_path, env)
    assert list(temp_dir.iterdir()) == []
    return result, read_log(log_path)


NOTHING_RESTORED = "nothing was restored"
UNCLEAR = "its result is unclear"


def test_restore_failed_load_with_a_checked_empty_database_can_be_retried(tmp_path):
    result, log = _restore_case(tmp_path, FAKE_PG_RESTORE_EXIT="1")

    assert result.returncode != 0
    assert "pg_restore: error: fake failure" in result.stderr
    assert NOTHING_RESTORED in result.stderr
    assert UNCLEAR not in result.stderr
    assert not any("finalize-restore" in line or "ANALYZE" in line for line in log)


@pytest.mark.parametrize(
    "overrides",
    [
        {"FAKE_PG_RESTORE_EXIT": "1", "FAKE_TARGET_AFTER_LOAD": "found: trips"},
        {"FAKE_PG_RESTORE_EXIT": "1", "FAKE_TARGET_AFTER_LOAD": ""},
        {"FAKE_PG_RESTORE_EXIT": "1", "FAKE_SESSION_STATE": "open"},
        {"FAKE_PG_RESTORE_EXIT": "1", "FAKE_SESSION_STATE": ""},
        {"FAKE_PG_RESTORE_EXIT": "1", "FAKE_CUT_OUTPUT": "load"},
        {"FAKE_CUT_OUTPUT": "load"},
        {"FAKE_PG_RESTORE_EXIT": "1", "FAKE_TOC_CONTENT": "1; 0 0 BLOB - 16400 mileage", **V1_IMAGE},
        {"FAKE_CLIENT_EXIT": "125"},
    ],
    ids=[
        "holds-data", "no-answer", "session-open", "session-unknown", "no-marker",
        "success-without-marker", "no-table-to-look-for", "client-fails-after-success",
    ],
)
def test_restore_never_claims_an_unchecked_rollback(tmp_path, overrides):
    result, log = _restore_case(tmp_path, **overrides)

    assert result.returncode != 0
    assert ("a message from the frontend" in result.stderr) == ("FAKE_CLIENT_EXIT" in overrides)
    assert UNCLEAR in result.stderr
    assert "restart db" in result.stderr
    assert NOTHING_RESTORED not in result.stderr
    assert not any("finalize-restore" in line or "ANALYZE" in line for line in log)


@pytest.mark.parametrize("signum", [signal.SIGHUP, signal.SIGINT, signal.SIGTERM])
def test_restore_signal_during_the_load_stops_it_and_reports_unclear(tmp_path, signum):
    _, restore_script = install_scripts(tmp_path)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    started = tmp_path / "load-started"
    temp_dir = tmp_path / "restore-temp"
    temp_dir.mkdir()
    archive, _ = write_archive_with_sidecar(tmp_path / "d", "mileage-x.dump", FAKE_ARCHIVE_BYTES)
    log_path = tmp_path / "fake.log"
    env = restore_env(
        bin_dir, log_path, FAKE_TOC_CONTENT=OWNED_TOC, FAKE_LOAD_STARTED=str(started), TMPDIR=str(temp_dir)
    )
    process = subprocess.Popen(
        ["bash", str(restore_script), str(archive)],
        cwd=tmp_path, env=env, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        # bash cannot trap a signal it inherits as ignored, as SIGINT is when
        # pytest itself runs in the background.
        preexec_fn=lambda: signal.signal(signum, signal.SIG_DFL),
    )
    deadline = time.monotonic() + 20
    while not started.exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    process.send_signal(signum)
    # The pipes reach end of file only once every process of the load is gone.
    _, stderr = process.communicate(timeout=20)

    assert process.returncode == 128 + signum
    assert UNCLEAR in stderr
    assert NOTHING_RESTORED not in stderr
    assert list(temp_dir.iterdir()) == []
    assert not any("finalize-restore" in line for line in read_log(log_path))


def test_restore_signal_before_finalizing_says_the_restore_is_unfinished(tmp_path):
    result, log = _restore_case(tmp_path, FAKE_SIGNAL_AT_FINALIZE="1")

    assert result.returncode == 143
    assert "data restored" in result.stderr
    assert "Keep the app stopped" in result.stderr
    assert not any("ANALYZE" in line for line in log)


# ---------------------------------------------------------------------------
# Signing every account out, and a changing archive
# ---------------------------------------------------------------------------


def _version_step(log: list[str]) -> int:
    [statement] = [line for line in log if "odograph-signed-out" in line]
    [step] = re.findall(r"SET auth_version = auth_version \+ ([0-9]+);", statement)
    return int(step)


@pytest.mark.parametrize("toc", [OWNED_TOC, LEDGER_TOC], ids=["owned", "no-service-schema"])
def test_restore_signs_accounts_out_with_a_new_amount_each_time(tmp_path, toc):
    steps = []
    for name in ("first", "second"):
        case = tmp_path / name
        case.mkdir()
        result, log = _restore_case(case, FAKE_TOC_CONTENT=toc)
        assert result.returncode == 0, result.stderr
        steps.append(_version_step(log))

    assert steps[0] != steps[1]
    assert all(1_000_000_000 <= step < 1_000_000_000 + 2**48 for step in steps)


@pytest.mark.parametrize(
    ("bytes_drawn", "expected"),
    [("0 0 0 0 0 0", 0), ("255 255 255 255 255 255", 2**48 - 1), (" 1   0  0 0 8 9", 2**40 + 8 * 256 + 9)],
)
def test_restore_version_step_uses_every_random_byte(tmp_path, bytes_drawn, expected):
    result, log = _restore_case(tmp_path, tools={"od": f"#!/bin/sh\necho '{bytes_drawn}'"})

    assert result.returncode == 0, result.stderr
    assert _version_step(log) == 1_000_000_000 + expected


@pytest.mark.parametrize(
    "od", ["exit 1", "exit 0", "echo 1 2 3 4 5", "echo 1 2 3 4 5 256", "echo 1 2 3 4 5 x"],
    ids=["failed", "silent", "short", "out-of-range", "malformed"],
)
def test_restore_without_random_bytes_is_unfinished(tmp_path, od):
    result, log = _restore_case(tmp_path, tools={"od": f"#!/bin/sh\n{od}"})

    assert result.returncode == 1
    assert "could not read random bytes" in result.stderr
    assert "data restored" in result.stderr
    assert "Keep the app stopped; restore into a fresh database" in result.stderr
    assert not any("odograph-signed-out" in line or "ANALYZE" in line for line in log)


@pytest.mark.parametrize(
    ("overrides", "returncode"),
    [
        ({"FAKE_SIGN_OUT_EXIT": "1"}, 1),
        ({"FAKE_SIGN_OUT_ANSWER": ""}, 1),
        ({"FAKE_SIGNAL_AT_SIGN_OUT": "1"}, 143),
    ],
    ids=["failed-statement", "no-answer", "interrupted"],
)
def test_restore_that_cannot_sign_accounts_out_is_unfinished(tmp_path, overrides, returncode):
    result, log = _restore_case(tmp_path, **overrides)

    assert result.returncode == returncode
    assert "data restored" in result.stderr
    assert "Keep the app stopped; restore into a fresh database" in result.stderr
    assert "Restore complete" not in result.stdout
    assert not any("ANALYZE" in line for line in log)


# Changes the archive from inside a tool the restore runs at a known point.
ARCHIVE_CHANGES = {
    "rewritten": 'printf changed > "$ARCHIVE_TARGET"',
    "same-size": 'cp "$ARCHIVE_TARGET" "$ARCHIVE_TARGET.new"; mv "$ARCHIVE_TARGET.new" "$ARCHIVE_TARGET"',
    "touched": 'touch -t 200101010000 "$ARCHIVE_TARGET"',
    "symlink-swapped": 'ln -s other.dump "$ARCHIVE_LINK.new"; mv "$ARCHIVE_LINK.new" "$ARCHIVE_LINK"',
    "removed": 'rm "$ARCHIVE_TARGET"',
}


def _change_during(tmp_path: Path, change: str, stage: str):
    """Restore through a symlink while something changes the archive."""
    _, restore_script = install_scripts(tmp_path)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log_path = tmp_path / "fake.log"
    archive, _ = write_archive_with_sidecar(tmp_path / "d", "real.dump", FAKE_ARCHIVE_BYTES)
    write_archive_with_sidecar(tmp_path / "d", "other.dump", FAKE_ARCHIVE_BYTES)
    link = tmp_path / "d" / "latest.dump"
    link.symlink_to("real.dump")
    env = restore_env(bin_dir, log_path, FAKE_TOC_CONTENT=OWNED_TOC)
    env.update(ARCHIVE_TARGET=str(archive), ARCHIVE_LINK=str(link))
    marker = "--list" if stage == "checks" else "--single-transaction"
    _write_executable(
        bin_dir / "pg_restore",
        "#!/usr/bin/env bash\n"
        f'case "$*" in *{marker}*) {change} ;; esac\n'
        'exec "$FAKE_SELF" exec -T db pg_restore "$@"',
    )
    result = run_script(restore_script, ["--skip-checksum", str(link)], tmp_path, env)
    return result, read_log(log_path)


# A removed archive already fails the next read.
@pytest.mark.parametrize("change", [name for name in ARCHIVE_CHANGES if name != "removed"])
def test_restore_refuses_an_archive_that_changed_after_the_checks(tmp_path, change):
    result, log = _change_during(tmp_path, ARCHIVE_CHANGES[change], "checks")

    assert result.returncode == 1
    assert "latest.dump changed after it was checked; nothing was restored" in result.stderr
    assert not any("--single-transaction" in line for line in log)


@pytest.mark.parametrize("change", ARCHIVE_CHANGES.values(), ids=ARCHIVE_CHANGES.keys())
def test_restore_does_not_trust_an_archive_that_changed_during_the_load(tmp_path, change):
    result, log = _change_during(tmp_path, change, "load")

    assert result.returncode == 1
    assert "latest.dump changed while it was loading" in result.stderr
    assert "cannot be trusted" in result.stderr
    assert "Keep the app stopped; restore into a fresh database" in result.stderr
    assert "Restore complete" not in result.stdout
    assert not any("finalize-restore" in line or "ANALYZE" in line for line in log)


# Stand-ins that accept only one form of stat, as the real ones do.
_BSD_STAT = r"""#!/usr/bin/env bash
[ "$1 $2 $3" = "-L -f %d:%i:%z:%Fm" ] || { echo "stat: illegal option -- c" >&2; exit 1; }
exec "$REAL_STAT" -L -c '%d:%i:%s:%.9Y' "$4"
"""
_GNU_STAT = r"""#!/usr/bin/env bash
[ "$1 $2" = "-L -c" ] || exit 64
exec "$REAL_STAT" "$@"
"""


@pytest.mark.parametrize("stat", [_BSD_STAT, _GNU_STAT], ids=["bsd", "gnu"])
@pytest.mark.parametrize("changes", [False, True], ids=["steady", "changing"])
def test_restore_watches_the_archive_with_either_stat(tmp_path, stat, changes):
    tools = {"stat": stat}
    if changes:
        tools["pg_restore"] = (
            '#!/usr/bin/env bash\ncase "$*" in *--single-transaction*) touch -t 200101010000 d/mileage-x.dump ;; esac\n'
            'exec "$FAKE_SELF" exec -T db pg_restore "$@"'
        )
    result, _ = _restore_case(tmp_path, tools=tools, REAL_STAT=shutil.which("stat"))

    assert result.returncode == (1 if changes else 0), result.stderr
    assert ("changed while it was loading" in result.stderr) == changes


@pytest.mark.parametrize("stat", ["exit 1", "exit 0", "echo unknown", "echo '1:2::'"])
def test_restore_stops_when_it_cannot_read_the_archive_details(tmp_path, stat):
    result, log = _restore_case(tmp_path, tools={"stat": f"#!/bin/sh\n{stat}"})

    assert result.returncode == 1
    assert "could not read the file details" in result.stderr
    assert "nothing was changed" in result.stderr
    assert not any("pg_restore" in line for line in log)
    _assert_nothing_touched(log)


@pytest.mark.parametrize("target", ["", "psql noise"])
def test_restore_refuses_a_target_it_cannot_read(tmp_path, target):
    result, log = _restore_case(tmp_path, FAKE_EMPTY_TARGET_RESULT=target)

    assert result.returncode != 0
    assert "could not tell whether the mileage database is empty" in result.stderr
    assert not any("--single-transaction" in line for line in log)


# ---------------------------------------------------------------------------
# Archive version against the app image
# ---------------------------------------------------------------------------


def _assert_nothing_touched(log: list[str]) -> None:
    for marker in ("prepare-restore", "CREATE SCHEMA", "--single-transaction"):
        assert not any(marker in line for line in log), marker


def _policy(*versions: int, floor: int = 52) -> dict[str, str]:
    known = " ".join(map(str, versions))
    return {"FAKE_POLICY_ANSWER": f"odograph-schema-policy {floor} {known} end"}


@pytest.mark.parametrize("toc", [OWNED_TOC, LEDGER_TOC], ids=["owned", "no-service-schema"])
def test_restore_refuses_an_archive_newer_than_a_v1_image(tmp_path, toc):
    result, log = _restore_case(
        tmp_path, FAKE_TOC_CONTENT=toc, FAKE_ARCHIVE_VERSION="52", FAKE_IMAGE_VERSION="51", **V1_IMAGE
    )

    assert result.returncode != 0
    assert "schema version 52" in result.stderr
    assert "up to 51" in result.stderr
    assert "Nothing was changed" in result.stderr
    _assert_nothing_touched(log)


@pytest.mark.parametrize("version", ["9", "52"])
def test_restore_into_a_v1_image_accepts_an_equal_or_older_archive(tmp_path, version):
    result, _ = _restore_case(
        tmp_path, FAKE_ARCHIVE_VERSION=version, FAKE_IMAGE_VERSION="52", FAKE_SCHEMA_VERSION=version,
        **V1_IMAGE,
    )

    assert result.returncode == 0, result.stderr


def _refused(case: str, message: str, toc: str = OWNED_TOC):
    return pytest.param(case, message, toc, id=f"{case}-{'owned' if toc == OWNED_TOC else 'no-service-schema'}")


@pytest.mark.parametrize(
    ("case", "message", "toc"),
    [
        _refused("newer", "schema version 53, but the installed release only knows versions up to 52"),
        _refused("newer", "schema version 53, but the installed release only knows versions up to 52", LEDGER_TOC),
        _refused("unknown-below-known", "migration 53, which the installed release does not know"),
        _refused("one-below-floor", "schema version 51, but the oldest the installed release can upgrade is 52"),
        _refused("gap-at-floor", "damaged: migration 52 is missing"),
    ],
)
def test_restore_refuses_an_archive_the_image_does_not_support(tmp_path, case, message, toc):
    archive, known, _, _ = LEDGER_CASES[case]
    result, log = _restore_case(
        tmp_path, FAKE_TOC_CONTENT=toc, FAKE_ARCHIVE_VERSIONS=" ".join(map(str, sorted(archive))),
        **_policy(*sorted(known)),
    )

    assert result.returncode == 1
    assert message in result.stderr
    assert "Nothing was changed" in result.stderr
    if "damaged" in message:
        assert "Restore the last good backup, and do not start any release" in result.stderr
    _assert_nothing_touched(log)


def test_restore_accepts_a_supported_archive_with_its_ledger_in_any_order(tmp_path):
    result, log = _restore_case(
        tmp_path, FAKE_ARCHIVE_VERSIONS=" ".join(map(str, (100, *sorted(TO_52)))), **_policy(*sorted(TO_52), 53, 100)
    )

    assert result.returncode == 0, result.stderr
    assert "Archive schema version 100 is supported by the app image (newest 100)" in result.stdout
    assert not any("odograph-newest-migration" in line for line in log)


ROLE_SETUP_SIGNS = {
    "policy": "4; 3256 1 POLICY public trips account_isolation odograph_migrate",
    "owner": "4; 1259 1 TABLE public trips odograph_migrate",
}


@pytest.mark.parametrize(
    ("version", "entry"), [(100, ""), *((52, entry) for entry in ROLE_SETUP_SIGNS.values())],
    ids=["migrated-by-2.0", *ROLE_SETUP_SIGNS],
)
def test_restore_refuses_an_archive_that_lost_its_role_state(tmp_path, version, entry):
    versions = [*sorted(TO_52), *([100] if version == 100 else [])]
    result, log = _restore_case(
        tmp_path, FAKE_TOC_CONTENT=f"{LEDGER_TOC}\n{entry}", FAKE_ARCHIVE_VERSIONS=" ".join(map(str, versions)),
        **_policy(*sorted(TO_52), 100),
    )

    assert result.returncode == 1
    assert "lacks the managed role state" in result.stderr and "Nothing was changed" in result.stderr
    _assert_nothing_touched(log)


@pytest.mark.parametrize("table", [STATE_TABLE, METADATA_TABLE, ""], ids=["state-only", "metadata-only", "neither"])
@pytest.mark.parametrize("version", [52, 100])
def test_restore_refuses_an_archive_with_half_a_role_state(tmp_path, version, table):
    versions = [*sorted(TO_52), *([100] if version == 100 else [])]
    result, log = _restore_case(
        tmp_path, FAKE_TOC_CONTENT=SERVICE_SCHEMA + table + LEDGER_TOC,
        FAKE_ARCHIVE_VERSIONS=" ".join(map(str, versions)), **_policy(*sorted(TO_52), 100))

    assert result.returncode == 1
    assert "lacks the managed role state" in result.stderr and "Nothing was changed" in result.stderr
    _assert_nothing_touched(log)


@pytest.mark.parametrize("image", ["current", "1.x"])
def test_restore_still_accepts_a_1x_archive_that_never_had_roles(tmp_path, image):
    policy = _policy(*sorted(TO_52), 100) if image == "current" else {"FAKE_IMAGE_VERSION": "52", **V1_IMAGE}
    toc = LEDGER_TOC + "\n4; 1259 1 TABLE public trips mileage\n5; 0 0 ROW SECURITY public trips mileage"
    result, log = _restore_case(tmp_path, FAKE_TOC_CONTENT=toc, FAKE_SCHEMA_VERSION="52", **policy)

    assert result.returncode == 0, result.stderr
    assert "startup migrations, if any, will run" in result.stdout or image == "1.x"
    assert not any("finalize-restore" in line for line in log)


def test_restore_and_the_app_agree_on_the_first_2_0_migration():
    source = (REPO_ROOT / "scripts" / "restore_database.sh").read_text()
    assert re.findall(r"^FIRST_2_0_MIGRATION=(\d+)$", source, re.M) == [str(FIRST_2_0_MIGRATION)]


@pytest.mark.parametrize("failed", ["FAKE_ADDED_EXIT", "FAKE_SCHEMA_QUERY_EXIT"])
def test_restore_that_cannot_read_what_it_applied_names_the_release_it_used(tmp_path, failed):
    result, _ = _restore_case(
        tmp_path, FAKE_SCHEMA_VERSION="100", FAKE_ARCHIVE_VERSIONS=" ".join(map(str, (*sorted(TO_52), 100))),
        **{failed: "1"}, **_policy(*sorted(TO_52), 53, 100))

    assert result.returncode == 0, result.stderr
    assert "could not read which migrations the restore applied" in result.stderr
    assert "start the release this restore used" in result.stdout
    assert "exact application release" not in result.stdout and "The restore migrated" not in result.stdout


@pytest.mark.parametrize(
    ("added", "migrated"), [("53", True), ("", False)], ids=["lower-number", "nothing"],
)
def test_restore_guidance_follows_the_set_of_migrations(tmp_path, added, migrated):
    result, _ = _restore_case(
        tmp_path, FAKE_TOC_CONTENT=OWNED_TOC, FAKE_SCHEMA_VERSION="100", FAKE_ADDED_VERSIONS=added,
        FAKE_ARCHIVE_VERSIONS=" ".join(map(str, (*sorted(TO_52), 100))),
        **_policy(*sorted(TO_52), 53, 100),
    )

    assert result.returncode == 0, result.stderr
    assert ("start the release this restore used" in result.stdout) == migrated
    assert ("exact application release that produced this backup" in result.stdout) != migrated
    assert ("applied migration 53" in result.stdout) == migrated


def test_restore_and_the_app_classify_every_ledger_alike(tmp_path):
    source = (REPO_ROOT / "scripts" / "restore_database.sh").read_text()
    function = re.search(r"^classify_archive\(\) \{\n.*?^\}$", source, re.M | re.S).group(0)
    words = {"unknown_migration": "unknown", "too_old": "old"}
    calls, expected = [], []
    for name, (applied, known, status, number) in LEDGER_CASES.items():
        ledger = " ".join(map(str, sorted(applied)))
        policy = " ".join(map(str, (SCHEMA_FLOOR, *sorted(known))))
        calls.append(f"archive_versions=' {ledger}'\nprintf '%s: %s\\n' {name} \"$(classify_archive '{policy}')\"")
        expected.append(f"{name}: {words.get(status, status)}" + ("" if number is None else f" {number}"))
        try:
            check_ledger(applied, known)
        except SchemaRefusedError as refusal:
            assert refusal.status == status, name
        else:
            assert status == "supported", name
    script = tmp_path / "classify.sh"
    script.write_text("set -euo pipefail\n" + function + "\n" + "\n".join(calls) + "\n")

    result = subprocess.run(["bash", str(script)], capture_output=True, text=True, timeout=10)

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == expected


@pytest.mark.parametrize(
    "overrides",
    [
        {"FAKE_POLICY_EXIT": "1"},
        {"FAKE_POLICY_EXIT": "1", **V1_IMAGE},
        {"FAKE_POLICY_ANSWER": ""},
        {"FAKE_POLICY_ANSWER": "odograph-schema-policy"},
        {"FAKE_POLICY_ANSWER": "odograph-schema-policy end"},
        {"FAKE_POLICY_ANSWER": "odograph-schema-policy none"},
        {"FAKE_POLICY_ANSWER": "odograph-schema-policy nothing end"},
        {"FAKE_POLICY_ANSWER": "odograph-schema-policy 52 end"},
        {"FAKE_POLICY_ANSWER": "odograph-schema-policy none end\nodograph-schema-policy none end"},
        {"FAKE_POLICY_ANSWER": "odograph-schema-policy 52 " + " ".join(map(str, sorted(TO_52)))},
        _policy(*range(1, 52)),
        _policy(*sorted(TO_52), 100, 53),
        _policy(*sorted(TO_52), floor=0),
        _policy(1, 2, 3, floor="3x"),
    ],
    ids=["failed", "failed-after-none", "silent", "empty", "no-policy-words", "none-cut-off", "other-word",
         "no-known", "twice", "cut-off", "floor-not-known", "out-of-order", "no-floor", "malformed"],
)
def test_restore_stops_on_an_unusable_policy_answer(tmp_path, overrides):
    result, log = _restore_case(tmp_path, **overrides)

    assert result.returncode == 1
    assert "could not read from the app image which schema versions it supports" in result.stderr
    assert "nothing was changed" in result.stderr
    _assert_nothing_touched(log)


V1_DB_MODULE = "import pathlib\nMIGRATIONS_DIR = pathlib.Path(__file__).resolve().parent.parent / 'migrations'\n"
BROKEN_DB_MODULES = {
    "no-module": None,
    "failed-import": "import a_module_that_is_not_installed\n",
    "only-a-floor": V1_DB_MODULE + "SCHEMA_FLOOR = 52\n",
    "only-known": V1_DB_MODULE + "def known_migrations():\n    return {1}\n",
    "no-migrations": V1_DB_MODULE + "SCHEMA_FLOOR = 52\ndef known_migrations():\n    return set()\n",
}
UNVERSIONED = {
    "missing": {"FAKE_TOC_CONTENT": "1; 0 0 TABLE public trips mileage", "FAKE_SCHEMA_QUERY_EXIT": "1"},
    "empty": {"FAKE_LEDGER": "COPY public.schema_migrations (version, applied_at) FROM stdin;\n\\."},
}


def _restore_with_image_tree(tmp_path: Path, tree: Path, ledger: str):
    return _restore_case(tmp_path, FAKE_APP_TREE=str(tree), FAKE_PYTHON=sys.executable, **UNVERSIONED[ledger])


def _image_tree(tmp_path: Path, db_module: str | None) -> Path:
    tree = tmp_path / "image"
    (tree / "app").mkdir(parents=True)
    (tree / "app" / "__init__.py").write_text("")
    if db_module is not None:
        (tree / "app" / "db.py").write_text(db_module)
    (tree / "migrations").mkdir()
    (tree / "migrations" / "001_init.sql").write_text("SELECT 1;")
    return tree


@pytest.mark.parametrize("ledger", UNVERSIONED)
def test_restore_refuses_an_unversioned_archive_with_this_release(tmp_path, ledger):
    result, log = _restore_with_image_tree(tmp_path, REPO_ROOT, ledger)

    assert result.returncode == 1
    assert "no record of applied migrations" in result.stderr
    assert "Nothing was changed" in result.stderr
    _assert_nothing_touched(log)


@pytest.mark.parametrize("ledger", UNVERSIONED)
def test_restore_keeps_accepting_an_unversioned_archive_with_a_v1_image(tmp_path, ledger):
    result, log = _restore_with_image_tree(tmp_path, _image_tree(tmp_path, V1_DB_MODULE), ledger)

    assert result.returncode == 0, result.stderr
    if ledger == "missing":
        assert "predates any migration" in result.stderr
        assert not any("odograph-newest-migration" in line for line in log)
    else:
        assert "Archive schema version 0 is supported by the app image (newest 1)" in result.stdout


@pytest.mark.parametrize("ledger", UNVERSIONED)
@pytest.mark.parametrize("module", BROKEN_DB_MODULES)
def test_restore_refuses_any_archive_with_a_broken_image(tmp_path, module, ledger):
    result, log = _restore_with_image_tree(tmp_path, _image_tree(tmp_path, BROKEN_DB_MODULES[module]), ledger)

    assert result.returncode == 1
    assert "could not read from the app image which schema versions it supports" in result.stderr
    _assert_nothing_touched(log)


COPY_HEADER = "COPY public.schema_migrations (version, applied_at) FROM stdin;"


@pytest.mark.parametrize(
    "overrides",
    [
        {"FAKE_LEDGER": "SET row_security = off;"},
        {"FAKE_LEDGER": f"{COPY_HEADER}\n51\tx"},
        {"FAKE_LEDGER": f"{COPY_HEADER}\n51\tx\n5x\tx\n\\."},
        {"FAKE_LEDGER": f"{COPY_HEADER}\n\\N\tx\n\\."},
        {"FAKE_LEDGER": "COPY public.schema_migrations (applied_at) FROM stdin;\n51\n\\."},
        {"FAKE_LEDGER": f"{COPY_HEADER}\n1\tx\n\\.\n{COPY_HEADER}\n2\tx\n\\."},
        {"FAKE_LEDGER_EXIT": "1"},
        {"FAKE_CUT_OUTPUT": "ledger"},
    ],
    ids=["no-table", "cut-off", "malformed", "null", "no-version", "twice", "failed", "no-marker"],
)
def test_restore_stops_on_an_unreadable_archive_version(tmp_path, overrides):
    result, log = _restore_case(tmp_path, **overrides)

    assert result.returncode != 0
    assert "could not read the schema version" in result.stderr
    _assert_nothing_touched(log)


@pytest.mark.parametrize(
    "overrides",
    [
        {"FAKE_IMAGE_EXIT": "1"},
        {"FAKE_IMAGE_ANSWER": ""},
        {"FAKE_IMAGE_ANSWER": "odograph-newest-migration x"},
        {"FAKE_IMAGE_ANSWER": "odograph-newest-migration 51\nodograph-newest-migration 52"},
    ],
    ids=["failed", "silent", "malformed", "twice"],
)
def test_restore_stops_on_an_unusable_v1_image_answer(tmp_path, overrides):
    result, log = _restore_case(tmp_path, **V1_IMAGE, **overrides)

    assert result.returncode != 0
    assert "could not read the newest migration from the app image" in result.stderr
    _assert_nothing_touched(log)


def test_restore_cut_off_table_of_contents_is_not_an_old_archive(tmp_path):
    result, log = _restore_case(
        tmp_path, FAKE_TOC_CONTENT="1; 0 0 TABLE public trips mileage", FAKE_CUT_OUTPUT="toc"
    )

    assert result.returncode != 0
    assert "pg_restore --list failed" in result.stderr
    _assert_nothing_touched(log)


@pytest.mark.parametrize(
    ("toc", "expected"),
    [(OWNED_TOC, "Archive schema version: 52"), ("1; 0 0 TABLE public trips mileage", "Archive schema version: none")],
)
def test_restore_verify_only_prints_the_archive_version(tmp_path, toc, expected):
    _, restore_script = install_scripts(tmp_path)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log_path = tmp_path / "fake.log"
    archive, _ = write_archive_with_sidecar(tmp_path / "d", "mileage-x.dump", FAKE_ARCHIVE_BYTES)
    env = restore_env(bin_dir, log_path, FAKE_TOC_CONTENT=toc)

    result = run_script(restore_script, ["--verify-only", str(archive)], tmp_path, env)

    assert result.returncode == 0, result.stderr
    assert expected in result.stdout
    assert not any(line.startswith("run ") or "psql" in line for line in read_log(log_path))


def test_restore_bootstraps_only_missing_legacy_extension_schemas(tmp_path):
    _, restore_script = install_scripts(tmp_path)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log_path = tmp_path / "fake.log"
    archive, _ = write_archive_with_sidecar(tmp_path / "d", "mileage-x.dump", FAKE_ARCHIVE_BYTES)

    toc = "\n".join(
        [
            "10; 0 0 EXTENSION - postgis_tiger_geocoder postgres",
            "11; 0 0 EXTENSION - postgis_topology postgres",
            "12; 2615 0 SCHEMA - tiger postgres",
            LEDGER_TOC,
        ]
    )
    env = restore_env(
        bin_dir,
        log_path,
        FAKE_TOC_CONTENT=toc,
    )
    result = run_script(restore_script, [str(archive)], tmp_path, env)

    assert result.returncode == 0, result.stderr
    sql = log_path.read_text()
    assert "CREATE SCHEMA IF NOT EXISTS tiger;" not in sql
    assert "CREATE SCHEMA IF NOT EXISTS tiger_data;" in sql
    assert "CREATE SCHEMA IF NOT EXISTS topology;" in sql
    assert sql.index("CREATE SCHEMA") < sql.index("--single-transaction")


def test_restore_bootstrap_failure_never_starts_the_load(tmp_path):
    result, log = _restore_case(
        tmp_path, FAKE_TOC_CONTENT="11; 0 0 EXTENSION - postgis_topology postgres\n" + LEDGER_TOC,
        FAKE_BOOTSTRAP_EXIT="1",
    )

    assert result.returncode != 0
    assert NOTHING_RESTORED in result.stderr
    assert not any("--single-transaction" in line for line in log)


def test_restore_does_not_bootstrap_schemas_present_in_archive(tmp_path):
    _, restore_script = install_scripts(tmp_path)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log_path = tmp_path / "fake.log"
    archive, _ = write_archive_with_sidecar(tmp_path / "d", "mileage-x.dump", FAKE_ARCHIVE_BYTES)

    toc = "\n".join(
        [
            "10; 0 0 EXTENSION - postgis_tiger_geocoder postgres",
            "11; 0 0 EXTENSION - postgis_topology postgres",
            "12; 2615 0 SCHEMA - tiger postgres",
            LEDGER_TOC,
            "13; 2615 0 SCHEMA - tiger_data postgres",
            "14; 2615 0 SCHEMA - topology postgres",
        ]
    )
    env = restore_env(
        bin_dir,
        log_path,
        FAKE_TOC_CONTENT=toc,
    )
    result = run_script(restore_script, [str(archive)], tmp_path, env)

    assert result.returncode == 0, result.stderr
    sql = log_path.read_text()
    assert "CREATE SCHEMA IF NOT EXISTS" not in sql


def test_restore_native_archive_without_legacy_extensions_has_no_bootstrap(tmp_path):
    _, restore_script = install_scripts(tmp_path)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log_path = tmp_path / "fake.log"
    archive, _ = write_archive_with_sidecar(tmp_path / "d", "mileage-x.dump", FAKE_ARCHIVE_BYTES)

    env = restore_env(
        bin_dir,
        log_path,
        FAKE_TOC_CONTENT="10; 0 0 TABLE public trips mileage\n" + LEDGER_TOC,
    )
    result = run_script(restore_script, [str(archive)], tmp_path, env)

    assert result.returncode == 0, result.stderr
    sql = log_path.read_text()
    assert "CREATE SCHEMA IF NOT EXISTS" not in sql


def test_restore_every_exec_invocation_uses_dash_T(tmp_path):
    _, restore_script = install_scripts(tmp_path)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log_path = tmp_path / "fake.log"
    archive, _ = write_archive_with_sidecar(tmp_path / "d", "mileage-x.dump", FAKE_ARCHIVE_BYTES)

    env = restore_env(bin_dir, log_path)
    result = run_script(restore_script, [str(archive)], tmp_path, env)

    assert result.returncode == 0, result.stderr
    execs = exec_lines(log_path)
    assert execs
    for line in execs:
        assert " -T " in f" {line} "


# ---------------------------------------------------------------------------
# Static safety: no destructive tokens in either script
# ---------------------------------------------------------------------------


FORBIDDEN_TOKENS = ["--clean", "--create", "dropdb", "createdb", "down -v", "volume rm", "rm -rf"]


@pytest.mark.parametrize("script", [BACKUP_SCRIPT, RESTORE_SCRIPT])
def test_script_contains_no_destructive_tokens(script):
    text = script.read_text()
    for token in FORBIDDEN_TOKENS:
        assert token not in text, f"forbidden token {token!r} found in {script}"
