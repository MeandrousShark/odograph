from __future__ import annotations

import json
import os
import re
import signal
import socket
import subprocess
import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml


REPO_ROOT = Path(__file__).resolve().parents[1]
UPGRADE_SCRIPT = REPO_ROOT / "scripts" / "upgrade_check.sh"


def _write_executable(path: Path, content: str) -> Path:
    path.write_text(content + "\n")
    path.chmod(0o755)
    return path


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, text=True, check=True
    )
    return result.stdout.strip()


def _compose_yaml(db_image: str, app_marker: str) -> str:
    return f"""services:
  db:
    image: {db_image}
    environment:
      POSTGRES_PASSWORD: ${{POSTGRES_PASSWORD}}
  app:
    build: .
    environment:
      APP_MARKER: {app_marker}
"""


def _install_repo(
    tmp_path: Path,
    *,
    candidate_db_image: str = "db:stable",
    modern_auth: bool = False,
    no_bootstrap: bool = False,
    owned_schema: bool = False,
    schema: int = 26,
    example_signup: str = "1",
    candidate_detector_version: int = 2,
    base_migrations: tuple[int, ...] = (),
    candidate_migrations: tuple[int, ...] = (),
) -> tuple[Path, str, str]:
    repo = tmp_path / "repo"
    scripts_dir = repo / "scripts"
    migrations_dir = repo / "migrations"
    scripts_dir.mkdir(parents=True)
    migrations_dir.mkdir()
    source = UPGRADE_SCRIPT.read_text()
    # Fake Compose/curl never open a server. A real development site or
    # independent upgrade drill must not change these orchestration tests.
    source = source.replace(_extract_function(source, "port_in_use"), "port_in_use() { return 1; }")
    # The fake answers at once; a failing settle check must not poll for a minute.
    settle_call = 'wait_for_detector_settled "$BASE_DIR" 60'
    assert settle_call in source
    source = source.replace(settle_call, 'wait_for_detector_settled "$BASE_DIR" 0')
    reprocess_call = 'wait_for_detector_reprocessed "$CAND_DIR" "$to" "$v" 240'
    assert reprocess_call in source
    source = source.replace(reprocess_call, 'wait_for_detector_reprocessed "$CAND_DIR" "$to" "$v" 0')
    margin_call = 'wait_for_overlap_margin "$BASE_DIR" 90'
    assert margin_call in source
    source = source.replace(margin_call, 'wait_for_overlap_margin "$BASE_DIR" 0')
    _write_executable(scripts_dir / "upgrade_check.sh", source)
    if no_bootstrap:
        bootstrap_env = "'POSTGRES_PASSWORD=fake' 'INGEST_PASSWORD=fake'"
    elif owned_schema:
        bootstrap_env = "'POSTGRES_PASSWORD=fake' 'INITIAL_ADMIN_SIGNUP=1'"
    elif modern_auth:
        bootstrap_env = f"'POSTGRES_PASSWORD=fake' 'INGEST_PASSWORD=fake' 'INITIAL_ADMIN_SIGNUP={example_signup}'"
    else:
        bootstrap_env = "'POSTGRES_PASSWORD=fake' 'ADMIN_TOKEN=fake' 'INGEST_PASSWORD=fake'"
    _write_executable(
        scripts_dir / "generate_env.sh",
        "#!/usr/bin/env bash\n"
        f"printf '%s\\n' {bootstrap_env} > .env",
    )
    _write_executable(
        scripts_dir / "send_test_track.sh",
        "#!/usr/bin/env bash\n"
        "if [ \"${FAKE_SCHEMA_VERSION:-1}\" -ge 26 ]; then\n"
        "  [ \"${ODOGRAPH_TRACKING_USERNAME:-}\" = odograph_test ] || exit 97\n"
        "  [ \"${ODOGRAPH_TRACKING_SECRET:-}\" = synthetic-track-secret ] || exit 97\n"
        "  echo tracking-issued-login >> \"$FAKE_LOG\"\n"
        "fi\nexit 0",
    )
    _write_executable(
        scripts_dir / "backup_database.sh",
        "#!/usr/bin/env bash\n"
        "printf 'child|own-backup|%s|%s|%s\\n' \"$PWD\" \"${COMPOSE_FILE:-}\" \"${COMPOSE_CMD:-}\" >> \"$FAKE_LOG\"\n"
        "printf 'project|child|%s\\n' \"${COMPOSE_PROJECT_NAME-unset}\" >> \"$FAKE_LOG\"\n"
        "[ \"$1\" = --output ] && printf 'made by the base release\\n' > \"$2\"",
    )
    _write_executable(scripts_dir / "restore_database.sh", "#!/usr/bin/env bash\nexit 78")
    (scripts_dir / "dev_seed.py").write_text("raise SystemExit(0)\n")
    (repo / "compose.yaml").write_text(_compose_yaml("db:stable", "base"))
    (migrations_dir / "001_base.sql").write_text("SELECT 1;\n")
    runner = repo / "app" / "detector" / "runner.py"
    runner.parent.mkdir(parents=True)
    runner.write_text("DETECTOR_VERSION = 2  # v2: fixture\n")
    (repo / "app" / "db.py").write_text("DETECTOR_ADVISORY_LOCK_KEY = 0x6D696C6531  # fixture\n")
    (repo / "app" / "application_roles.py").write_text('SOURCES = ("bootstrap.sql", "001_base.sql")\n')
    (scripts_dir / "sql").mkdir()
    (scripts_dir / "sql" / "bootstrap.sql").write_text("SELECT 1;\n")
    (scripts_dir / "trip_record.py").write_text(_FAKE_TRIP_RECORD)
    if owned_schema:
        for version in range(2, schema + 1):
            (migrations_dir / f"{version:03d}_fixture.sql").write_text("SELECT 1;\n")
        for version in base_migrations:
            (migrations_dir / f"{version:03d}_fixture.sql").write_text("SELECT 1;\n")
        (scripts_dir / "dev_seed.py").write_text(
            "import os, pathlib\n"
            "assert pathlib.Path(os.environ['FAKE_SIGNUP_EMAIL']).read_text() == 'development@localhost.invalid'\n"
        )

    _git(repo, "init", "-q")
    _git(repo, "config", "user.name", "Upgrade Test")
    _git(repo, "config", "user.email", "upgrade@example.test")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "base")
    base_ref = _git(repo, "rev-parse", "HEAD")

    for version in candidate_migrations:
        (migrations_dir / f"{version:03d}_fixture.sql").write_text("SELECT 1;\n")
    (repo / "compose.yaml").write_text(_compose_yaml(candidate_db_image, "candidate"))
    runner.write_text(f"DETECTOR_VERSION = {candidate_detector_version}  # fixture\n")
    (repo / "app" / "release.py").write_text("RELEASE = 'candidate'\n")
    _write_executable(
        scripts_dir / "backup_database.sh",
        "#!/usr/bin/env bash\nset -u\n"
        "printf 'child|backup|%s|%s|%s\\n' \"$PWD\" \"${COMPOSE_FILE:-}\" \"${COMPOSE_CMD:-}\" >> \"$FAKE_LOG\"\n"
        "printf 'project|child|%s\\n' \"${COMPOSE_PROJECT_NAME-unset}\" >> \"$FAKE_LOG\"\n"
        "while [ \"$#\" -gt 0 ]; do\n"
        "  if [ \"$1\" = --output ]; then : > \"$2\"; exit 0; fi\n"
        "  shift\n"
        "done\n"
        "exit 1",
    )
    _write_executable(
        scripts_dir / "restore_database.sh",
        "#!/usr/bin/env bash\n"
        "printf 'child|restore|%s|%s|%s\\n' \"$PWD\" \"${COMPOSE_FILE:-}\" \"${COMPOSE_CMD:-}\" >> \"$FAKE_LOG\"\n"
        "printf 'project|child|%s\\n' \"${COMPOSE_PROJECT_NAME-unset}\" >> \"$FAKE_LOG\"\n"
        "for archive in \"$@\"; do :; done\n"
        "[ ! -s \"$archive\" ] || printf 'restored|%s|%s\\n' \"$PWD\" \"$(cat \"$archive\")\" >> \"$FAKE_LOG\"\n"
        # A database restored into the candidate has none of its later changes.
        "case \"$PWD\" in */cand/*) rm -f \"$FAKE_STAGE\" \"$FAKE_ROTATED_PASSWORD\" \"$FAKE_LINK_MARKER\";; esac\n"
        "exit 0",
    )
    _write_executable(scripts_dir / "db_image_identity.sh", _FAKE_IDENTITY_PROBE)
    (repo / "compose.build.override.yml").write_text(
        "services:\n  app:\n    build: .\n"
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "candidate")
    candidate_ref = _git(repo, "rev-parse", "HEAD")
    return repo, base_ref, candidate_ref


# The seeded device's trips, one an hour, before the drill edits them. The
# recorder shows them as edited, minus whatever FAKE_LOST_EDIT names once the
# detector was replayed.
_SEEDED_TRIPS = [
    {"id": n, "started_at": f"2026-01-01T{n:02d}:00:00+00:00", "ended_at": f"2026-01-01T{n:02d}:30:00+00:00",
     "distance_m": 1000.0} for n in range(1, 18)
]
_SEEDED_PLAN = json.dumps({
    "trips": _SEEDED_TRIPS, "split_point": {"id": 900, "at": "2026-01-01T01:15:00+00:00"}})


def _extract_last_line() -> str:
    source = (UPGRADE_SCRIPT.parent / "trip_record.py").read_text()
    [function] = re.findall(r"^def last_line\(.*?(?=^\S)", source, re.M | re.S)
    return function


# What the replay reports for each device the base release has points for.
_ALL_REPLAYED = "replayed 1 1 200 QA-IPHONE\nreplayed 1 2 37 test\nreplayed 1 3 1 postrestore-check"

# With the recorder's own last line, so that the two cannot drift apart.
_FAKE_TRIP_RECORD = f"SEEDED = {_SEEDED_TRIPS!r}\n" + _extract_last_line() + r"""
import json, os, pathlib, sys
args = sys.argv[1:]
assert args[:2] == ["trips", "--dir"] and args[3] == "--name" and args[5] == "--", args
assert args[-8:] == ["exec", "-T", "db", "psql", "-U", "mileage", "-d", "mileage"], args
directory, name = pathlib.Path(args[2]), args[4]
if os.environ.get("FAKE_RECORD_EXIT"):
    sys.exit(int(os.environ["FAKE_RECORD_EXIT"]))
stage = pathlib.Path(os.environ["FAKE_STAGE"])
lost = os.environ.get("FAKE_LOST_EDIT", "") if stage.exists() else ""
trips = {t["id"]: {"trip_id": t["id"], "device": "QA-IPHONE", "expenses": [], "notes": None, "exclusion": None,
                   "displayed_distance_m": t["distance_m"], **{k: t[k] for k in ("started_at", "ended_at", "distance_m")}}
         for t in SEEDED}
trips[1]["ended_at"] = "2026-01-01T01:15:00+00:00"
trips[101] = {**trips[1], "trip_id": 101, "started_at": trips[1]["ended_at"], "ended_at": SEEDED[0]["ended_at"]}
trips[3].update(ended_at=trips.pop(4)["ended_at"], notes="Drill: two legs, one visit")
trips[2]["notes"] = "Drill: picked up supplies" if lost != "notes" else None
trips[12]["exclusion"], trips[13]["exclusion"] = "not_my_vehicle", "not_deductible"
trips[8]["displayed_distance_m"] = 1050.0
trips[6]["expenses"] = [{"expense_id": 1, "category": "parking", "amount": 7.25}]
reshapes = [{"kind": kind} for kind in ("discard", "suppress", "force") if kind != lost]
rows = {"trip_record": [*trips.values()], "removed_or_reshaped": reshapes}
directory.mkdir(exist_ok=True)
(directory / (name + ".trips")).write_text("\n".join(
    [line for name, section in rows.items() for line in (f"== {name} ==", *map(json.dumps, section))]
    + [last_line(rows)]) + "\n")
"""


# The candidate's identity probe: the base image db:stable and every other
# image agree unless FAKE_IDENTITY_DIFFERS is set.
_FAKE_IDENTITY_PROBE = r"""#!/usr/bin/env bash
printf 'identity|%s|%s\n' "$1" "${CONTAINER_RUNTIME-}" >> "$FAKE_LOG"
if [ "$1" = "${FAKE_IDENTITY_FAIL_IMAGE:-}" ]; then
    echo "error: $1: no postgres binary found" >&2
    exit 1
fi
version=16.15
if [ "${FAKE_IDENTITY_DIFFERS:-}" = 1 ] && [ "$1" != db:stable ]; then version=16.16; fi
printf 'postgresql=%s postgis=3.6.4 geos=3.11.1 proj=9.8.1 glibc=2.36 icu=72.1\n' "$version"
"""


def _install_repo_with_db_service_drift(tmp_path: Path) -> tuple[Path, str, str]:
    repo, base_ref, candidate_ref = _install_repo(
        tmp_path, candidate_db_image="db:native"
    )
    compose = repo / "compose.yaml"
    compose.write_text(
        compose.read_text().replace(
            "      POSTGRES_PASSWORD: ${POSTGRES_PASSWORD}\n",
            "      POSTGRES_PASSWORD: ${POSTGRES_PASSWORD}\n"
            "      POSTGRES_USER: unexpected\n",
        )
    )
    _git(repo, "add", "compose.yaml")
    _git(repo, "commit", "-qm", "candidate db service drift")
    return repo, base_ref, _git(repo, "rev-parse", "HEAD")


_COMPOSE_BODY = r"""
original="$*"
printf 'compose|%s|%s\n' "$PWD" "$original" >> "$FAKE_LOG"
printf 'project|compose|%s\n' "${COMPOSE_PROJECT_NAME-unset}" >> "$FAKE_LOG"

published=
while [ "${1-}" = "-f" ]; do
    [ "$#" -ge 2 ] || exit 90
    case "$2" in compose.base-image.override.yml|compose.candidate-image.override.yml) published="$2" ;; esac
    if [ "$2" = "compose.candidate-image.override.yml" ]; then
        cp "$2" "$FAKE_OVERRIDE_CAPTURE"
    fi
    shift 2
done

# Both checkouts build one tag, so it holds whichever was built last.
build_app_image() {
    case "$PWD:${FAKE_FAILED_BUILD:-}" in */cand/*:candidate|*/base/*:rollback)
        [ ! -s "$FAKE_APP_IMAGE" ] || return 0 ;;
    esac
    printf '%s\n' "$PWD" > "$FAKE_APP_IMAGE"
}

case "${1-}" in
    config)
        cat compose.yaml
        ;;
    build)
        [ "$*" = "build app" ] && [ -z "$published" ] || exit 89
        build_app_image
        ;;
    up)
        printf '%s\n' "${PWD##*/}" > "$FAKE_PROJECT_FILE"
        # podman-compose 1.3.0 also starts the database with the app. It replaces
        # one from another checkout, which Podman refuses while an app depends on it.
        case "${0##*/} $original " in
            "podman-compose "*|*" db "*)
                if [ ! -f "$FAKE_DB_CONTAINER" ]; then
                    printf 'db-of-%s\n' "$PWD" > "$FAKE_DB_CONTAINER"
                elif [ "${0##*/}" = podman-compose ] && [ ! -f "$FAKE_APP_CONTAINER" ]; then
                    printf 'db-of-%s\n' "$PWD" > "$FAKE_DB_CONTAINER"
                fi
                ;;
        esac
        case " $original " in
            *" db "*)
                if [ -n "${FAKE_DB_EVENTS:-}" ]; then
                    case "$PWD" in
                        */cand/*)
                            printf 'candidate\n' >> "$FAKE_DB_EVENTS"
                            [ -z "${FAKE_ACTIVE_DB:-}" ] || printf 'candidate\n' > "$FAKE_ACTIVE_DB"
                            ;;
                        *)
                            printf 'base\n' >> "$FAKE_DB_EVENTS"
                            [ -z "${FAKE_ACTIVE_DB:-}" ] || printf 'base\n' > "$FAKE_ACTIVE_DB"
                            ;;
                    esac
                fi
                ;;
        esac
        case " $original " in
            *" app "|*" app")
                case "$PWD" in
                    */cand/*) side=candidate ;;
                    *) side=base ;;
                esac
                printf '%s\n' "$side" > "$FAKE_ACTIVE_APP"
                case " $original " in *" --build "*) build_app_image ;; esac
                # As Docker Compose does, an existing container starts again with
                # the image it was made from.
                if [ ! -f "$FAKE_APP_CONTAINER" ]; then
                    if [ -n "$published" ]; then
                        sed -n "s/^ *image: '\(.*\)'$/\1/p" "$published" > "$FAKE_APP_CONTAINER"
                    else
                        cat "$FAKE_APP_IMAGE" > "$FAKE_APP_CONTAINER"
                    fi
                fi
                : > "$FAKE_APP_CONTAINER.running"
                case "$PWD:${FAKE_APP_FAULT:-}" in */cand/*:database-replaced) echo new-db > "$FAKE_DB_CONTAINER" ;; esac
                if [ -n "${FAKE_INSTALL_CAPTURE:-}" ]; then
                    cat compose.yaml .env > "$FAKE_INSTALL_CAPTURE-$side"
                fi
                ;;
        esac
        case "$PWD" in
            */cand/*)
                case " $original " in
                    *" db "*)
                        if [ -n "${FAKE_DB_UP_EXIT:-}" ]; then
                            exit "$FAKE_DB_UP_EXIT"
                        fi
                        ;;
                esac
                ;;
        esac
        exit "${FAKE_UP_EXIT:-42}"
        ;;
    down)
        rm -f "$FAKE_APP_CONTAINER" "$FAKE_APP_CONTAINER.running" "$FAKE_DB_CONTAINER"
        ;;
    stop)
        rm -f "$FAKE_APP_CONTAINER.running"
        ;;
    start)
        : > "$FAKE_APP_CONTAINER.running"
        ;;
    run)
        case "$original" in *" run --name ${COMPOSE_PROJECT_NAME}-image-check --no-deps -T app python -c "*odograph-app-files*)
            image="$PWD"
            [ -n "$published" ] || image="$(cat "$FAKE_APP_IMAGE")"
            if [ -n "$published" ]; then
                sed -n "s/^ *image: '\(.*\)'$/\1/p" "$published" > "$FAKE_CHECKED_IMAGE"
            else
                printf '%s\n' "$image" > "$FAKE_CHECKED_IMAGE"
            fi
            cd "$image" && exec python3 -c "${!#}"
        ;; esac
        [ "$original" = "${original%% run *} run --rm --no-deps -T app python - QA-IPHONE test" ] || exit 95
        cat > "$FAKE_STAGE.program"
        echo replay > "$FAKE_STAGE"
        printf '%s\n' "${FAKE_REPLAYED-$FAKE_ALL_REPLAYED}"
        exit "${FAKE_REPLAY_EXIT:-0}"
        ;;
    exec)
        case "$original" in
            *"SELECT pg_advisory_lock(469920146737)"*)
                [ "${FAKE_LOCK_FAULT:-}" != refused ] || exit 3
                echo "$$" > "$FAKE_LOCK_HOLDER"
                for _ in $(seq 200); do
                    [ -f "$FAKE_LOCK_HOLDER" ] || exit 0
                    sleep 0.1
                done
                exit 0
                ;;
            *"SELECT a.pid AS detector_lock_holder"*)
                [ "${FAKE_LOCK_FAULT:-}" != stalled-probe ] || sleep 60
                if [ -f "$FAKE_LOCK_HOLDER" ] && { [ "${FAKE_LOCK_FAULT:-}" != lost ] || [ "$(cat "$FAKE_ACTIVE_APP")" = base ]; }; then
                    echo 4242
                fi
                exit 0
                ;;
            *"AS detector_lock_released"*"a.application_name = 'odograph-upgrade-drill'"*"l.granted AND a.pid = 4242"*)
                [ "${FAKE_LOCK_FAULT:-}" != stalled-release ] || sleep 60
                rm -f "$FAKE_LOCK_HOLDER"; exit 0 ;;
            *"AS points_to_replay"*) printf '%s\n' '1|1|200' '1|2|37' '1|3|1'; exit 0 ;;
            *"AS seeded_edits"*) printf '%s\n' "$FAKE_SEEDED_PLAN"; exit 0 ;;
            *"AS snapped_trips"*) printf '%s\n' 1; exit 0 ;;
            *pg_isready*) exit 0 ;;
            *"exec -T app python -")
                cat > "$FAKE_ISSUANCE_SCRIPT"
                [ "${FAKE_AUTH_FAULT:-}" != issuance-failed ] || exit 96
                printf '%s\n' '[["odograph_test", "synthetic-track-secret"], ["odograph_restore", "synthetic-restore-secret"]]'
                printf 'tracking|issued\n' >> "$FAKE_LOG"
                exit 0
                ;;
            *"exec -T app python - api-credentials "*)
                cat > "$FAKE_ISSUANCE_SCRIPT.api"
                [ "${FAKE_AUTH_FAULT:-}" != api-issuance-failed ] || exit 96
                # Tokens name the versions in force when they were issued.
                printf 'Authorization: Bearer issued-at-%s-new\n' "$(cat "$FAKE_VERSION_READS")"
                printf '{"refresh_token": "issued-at-%s-%s"}\n' "$(cat "$FAKE_VERSION_READS")" "$$"
                exit 0
                ;;
            *"python -m app.application_roles verify"*) exit 0 ;;
            *"AS detector_settled"*)
                if [ "${FAKE_DETECTOR_UNSETTLED:-}" = 1 ]; then printf '%s\n' f; else printf '%s\n' t; fi
                exit 0
                ;;
            *"AS overlap_margin_passed"*)
                if [ "${FAKE_OVERLAP_PENDING:-}" = 1 ]; then printf '%s\n' f; else printf '%s\n' t; fi
                exit 0
                ;;
            *"AS detector_reprocessed"*)
                echo reprocess > "$FAKE_STAGE"
                if [ "${FAKE_REPROCESS_PENDING:-}" = 1 ]; then printf '%s\n' f; else printf '%s\n' t; fi
                exit 0
                ;;
            *"source = 'detected' AND detector_version <> "*)
                printf '%s\n' "${FAKE_STALE_DETECTED_TRIPS:-0}"; exit 0 ;;
            *"FROM trips t ORDER BY id"*|*"FROM stays t ORDER BY id"*)
                case "$original" in *"FROM trips t"*) table=trips;; *) table=stays;; esac
                case "$PWD" in */cand/*) side=cand;; *) side=base;; esac
                # The candidate shows its own rows from this stage on.
                case "${FAKE_ROWS_FROM:-start}:$(cat "$FAKE_STAGE" 2>/dev/null)" in
                    start:*|replay:replay|*:reprocess) ;;
                    *) side=base ;;
                esac
                rows="${FAKE_EXACT_ROWS_DIR:-/nonexistent}/$side-$table"
                if [ -f "$rows" ]; then cat "$rows"; else printf '%s\n' '{"id": 1, "source": "manual"}'; fi
                exit 0
                ;;
            *"python -m app.manage_account list-accounts"*)
                printf 'ID\tLOGIN EMAIL\tROLE\tSTATUS\tEMAIL\n'
                printf '3\tother@example.invalid\tmember\tenabled\tverified\n'
                printf '7\tdevelopment@localhost.invalid\tadmin\tenabled\tunverified\n'
                exit 0
                ;;
            *"python -m app.manage_account reset-password 7")
                IFS= read -r confirmation
                [ "$confirmation" = yes ] || exit 93
                IFS= read -r password
                IFS= read -r confirmation
                [ "$password" = "$confirmation" ] || exit 94
                printf '%s' "$password" > "$FAKE_ROTATED_PASSWORD"
                printf 'auth|password-reset|candidate\n' >> "$FAKE_LOG"
                exit 0
                ;;
            *"INSERT INTO oidc_identities"*)
                : > "$FAKE_LINK_MARKER"
                printf 'auth|oidc-link|candidate\n' >> "$FAKE_LOG"
                exit 0
                ;;
            *"to_regclass('accounts') IS NOT NULL"*)
                if [ "${FAKE_MODERN_AUTH:-}" = 1 ]; then
                    printf '%s\n' t
                else
                    case "$PWD" in */cand/*) printf '%s\n' t;; *) printf '%s\n' f;; esac
                fi
                exit 0
                ;;
            *"to_regclass('accounts') IS NULL"*)
                if [ "${FAKE_AUTH_FAULT:-}" = rollback-accounts-present ]; then
                    printf '%s\n' f
                else
                    case "$PWD" in */cand/*) printf '%s\n' f;; *) printf '%s\n' t;; esac
                fi
                exit 0
                ;;
            *"to_regclass('oidc_identities') IS NULL"*)
                if [ "${FAKE_MODERN_AUTH:-}" = 1 ]; then
                    printf '%s\n' f
                else
                    case "$PWD" in */cand/*) printf '%s\n' f;; *) printf '%s\n' t;; esac
                fi
                exit 0
                ;;
            *"to_regclass('oidc_identities') IS NOT NULL"*)
                if [ "${FAKE_MODERN_AUTH:-}" = 1 ]; then
                    printf '%s\n' t
                else
                    printf '%s\n' f
                fi
                exit 0
                ;;
            *"to_regclass('local_admin') IS NULL"*)
                if [ "${FAKE_MODERN_AUTH:-}" = 1 ]; then
                    printf '%s\n' t
                else
                    printf '%s\n' f
                fi
                exit 0
                ;;
            *"SELECT id, auth_version FROM accounts"*)
                # Read once for the archive and once after each restore.
                reads=$(( $(cat "$FAKE_VERSION_READS" 2>/dev/null || echo 0) + 1 ))
                echo "$reads" > "$FAKE_VERSION_READS"
                case "$reads:${FAKE_AUTH_FAULT:-}" in
                    1:*) echo '7|1' ;;
                    *:small-step) echo '7|1000000000' ;;
                    *:same-versions|[24]:same-candidate-versions) echo '7|1000000001' ;;
                    *:lost-account) echo '8|1000000001' ;;
                    *) echo "7|$((1000000000 + reads))" ;;
                esac
                exit 0
                ;;
            *"count(*) FROM accounts WHERE email"*) printf '%s\n' 1; exit 0 ;;
            *"count(*) FROM oidc_identities oi JOIN accounts"*)
                if [ -f "$FAKE_LINK_MARKER" ]; then printf '%s\n' 1; else printf '%s\n' 0; fi
                exit 0
                ;;
            *"count(*) FROM oidc_identities"*)
                if [ -f "$FAKE_LINK_MARKER" ]; then printf '%s\n' 1; else printf '%s\n' 0; fi
                exit 0
                ;;
            *"count(*) FROM local_admin WHERE id = 1"*) printf '%s\n' 1; exit 0 ;;
            *"count(*) FROM ingest_credentials"*) printf '%s\n' 1; exit 0 ;;
            *known_migrations*)
                printf '%s\n' "${FAKE_IMAGE_MIGRATIONS-odograph-known-migrations $(seq -s ' ' "${FAKE_SCHEMA_VERSION:-1}") end}"
                exit 0
                ;;
            *"sh -c"*) printf '%s\n' 1; exit 0 ;;
            *"count(*) FROM trips"*) printf '%s\n' 1; exit 0 ;;
            *"count(*) FROM points"*)
                if [ -f "$FAKE_INGEST_MARKER" ]; then cat "$FAKE_INGEST_MARKER"; else printf '%s\n' 0; fi
                exit 0
                ;;
            *schema_migrations*)
                ledger="$(seq -s ' ' "${FAKE_SCHEMA_VERSION:-1}")"
                case "$PWD" in
                    */cand/*) ledger="${FAKE_CANDIDATE_LEDGER-$ledger}" ;;
                    *) ledger="${FAKE_BASE_LEDGER-$ledger}" ;;
                esac
                case "$original" in
                    *"max(version)"*) printf '%s\n' "${ledger##* }" ;;
                    *) printf '%s\n' "$ledger" | tr ' ' '\n' ;;
                esac
                exit 0
                ;;
            *postgis_full_version*)
                case "$PWD" in
                    */cand/*) printf '%s\n' "${FAKE_CANDIDATE_DB_VERSIONS:-PostgreSQL 16.15|POSTGIS=3.6.4}" ;;
                    *) printf '%s\n' 'PostgreSQL 16.15|POSTGIS=3.6.4' ;;
                esac
                exit 0
                ;;
            *psql*) printf '%s\n' row; exit 0 ;;
        esac
        exit 93
        ;;
    ps)
        [ "$#" -eq 2 ] && [ "$2" = -q ] || exit 98
        case "$PWD" in
            */cand/*) printf '%s\n' candidate-db-container ;;
            *) printf '%s\n' base-db-container ;;
        esac
        exit 0
        ;;
    *)
        printf 'unexpected compose invocation: %s\n' "$original" >&2
        exit 91
        ;;
esac
""".strip()


_RUNTIME_PREFLIGHT = r"""
if [ "${1-}" = ps ]; then
    case "$*" in
        *label=com.docker.compose.oneoff=True)
            [ "${FAKE_APP_FAULT:-}" != one-off ] || echo one-off-container; exit 0 ;;
        *label=com.docker.compose.service=app)
            [ "${FAKE_APP_FAULT:-}" != one-off ] || echo one-off-container ;;
    esac
    case "$*" in
        "ps -q "*label=com.docker.compose.service=app)
            [ ! -f "$FAKE_APP_CONTAINER.running" ] || echo app-container; exit 0 ;;
        "ps -aq "*label=com.docker.compose.service=app)
            [ ! -f "$FAKE_APP_CONTAINER" ] || echo app-container; exit 0 ;;
    esac
    case "$*" in *label=com.docker.compose.service=db*) ;; *) exit 98;; esac
    cat "$FAKE_DB_CONTAINER"
    exit 0
fi
# A container and an image both answer with the identity of the image's name.
case "$*" in
    "inspect --format {{.Image}} "*-image-check) echo "${FAKE_RESOLVED_IMAGE:-id of $(cat "$FAKE_CHECKED_IMAGE")}"; exit 0 ;;
    "image inspect --format {{.Id}} "*) echo "id of ${!#}"; exit 0 ;;
    "inspect --format {{.Image}} app-container") echo "id of $(cat "$FAKE_APP_CONTAINER")"; exit 0 ;;
    "rm app-container")
        [ ! -f "$FAKE_APP_CONTAINER.running" ] || exit 2
        [ "${FAKE_APP_FAULT:-}" != rm-refused ] || exit 2
        [ "${FAKE_APP_FAULT:-}" = container-stays ] || rm -f "$FAKE_APP_CONTAINER"
        exit 0 ;;
    "rm -f "*-image-check) exit 0 ;;
esac
if [ "${1-}" = volume ] && [ "${FAKE_VOLUME_FAILURE:-}" = 1 ] && [ -f "$FAKE_DB_EVENTS" ]; then
    if [ "$(wc -l < "$FAKE_DB_EVENTS")" -ge 2 ]; then
        case "${2-}" in
            ls) printf '%s_dbdata\n' "$(cat "$FAKE_PROJECT_FILE")"; exit 0;;
            rm) exit 73;;
        esac
    fi
fi
"""


def _install_frontend(bin_dir: Path, frontend: str) -> str:
    if frontend == "docker":
        _write_executable(
            bin_dir / "docker",
            "#!/usr/bin/env bash\nset -u\n"
            "if [ \"${1-}\" = compose ]; then shift\n"
            + _COMPOSE_BODY
            + "\nexit $?\nfi\n"
            "printf 'runtime|docker|%s\\n' \"$*\" >> \"$FAKE_LOG\"\n"
            + _RUNTIME_PREFLIGHT
            + "case \"${1-}\" in info) exit 0;; inspect) if [ \"$(cat \"${FAKE_ACTIVE_DB:-/dev/null}\" 2>/dev/null || true)\" = candidate ]; then printf '%s\\n' candidate-image-id >> \"${FAKE_INSPECT_EVENTS:-/dev/null}\"; printf '%s\\n' candidate-image-id; else printf '%s\\n' base-image-id >> \"${FAKE_INSPECT_EVENTS:-/dev/null}\"; printf '%s\\n' base-image-id; fi; exit 0;; volume|image) exit 0;; rmi) exit 0;; esac\n"
            "exit 92",
        )
        return "docker compose"

    _write_executable(bin_dir / "podman-compose", "#!/usr/bin/env bash\nset -u\n" + _COMPOSE_BODY)
    _write_executable(
        bin_dir / "podman",
        "#!/usr/bin/env bash\nset -u\n"
        "printf 'runtime|podman|%s\\n' \"$*\" >> \"$FAKE_LOG\"\n"
        + _RUNTIME_PREFLIGHT
        + "case \"${1-}\" in info) exit 0;; inspect) if [ \"$(cat \"${FAKE_ACTIVE_DB:-/dev/null}\" 2>/dev/null || true)\" = candidate ]; then printf '%s\\n' candidate-image-id >> \"${FAKE_INSPECT_EVENTS:-/dev/null}\"; printf '%s\\n' candidate-image-id; else printf '%s\\n' base-image-id >> \"${FAKE_INSPECT_EVENTS:-/dev/null}\"; printf '%s\\n' base-image-id; fi; exit 0;; volume|image) exit 0;; rmi) exit 0;; esac\n"
        "exit 92",
    )
    return "podman-compose"


def _run(
    repo: Path,
    args: list[str],
    tmp_path: Path,
    *,
    frontend: str = "podman",
    fail_up: bool = True,
    db_up_failure: str = "",
    volume_failure: bool = False,
    auth_fault: str = "",
    modern_auth: bool = False,
    owned_schema: bool = False,
    detector_unsettled: bool = False,
    extra_env: dict[str, str] | None = None,
) -> tuple[subprocess.CompletedProcess, Path, Path, Path]:
    bin_dir = tmp_path / "bin"
    scratch_root = tmp_path / "scratch"
    bin_dir.mkdir(exist_ok=True)
    scratch_root.mkdir(exist_ok=True)
    log_path = tmp_path / "fake.log"
    override_capture = tmp_path / "candidate-image.override.yml"
    compose_cmd = _install_frontend(bin_dir, frontend)
    _write_executable(
        bin_dir / "curl",
        "#!/usr/bin/env bash\nset -u\n"
        "args=\"$*\"\n"
        "url=\"${!#}\"\n"
        "printf 'http|%s\\n' \"$url\" >> \"$FAKE_LOG\"\n"
        "outfile=\"\"\n"
        "headerfile=\"\"\n"
        "password=\"\"\n"
        "jar=\"\"\n"
        "sent=\"\"\n"
        "email=\"\"\n"
        "basic=\"\"\n"
        "previous=\"\"\n"
        "for arg in \"$@\"; do\n"
        "  if [ \"$previous\" = -o ]; then outfile=\"$arg\"; fi\n"
        "  if [ \"$previous\" = -D ]; then headerfile=\"$arg\"; fi\n"
        "  if [ \"$previous\" = -c ]; then jar=\"$arg\"; fi\n"
        "  if [ \"$previous\" = -b ]; then sent=\"$arg\"; fi\n"
        "  if [ \"$previous\" = -u ]; then basic=\"$arg\"; fi\n"
        "  case \"$arg\" in password=*) password=\"${arg#password=}\";; esac\n"
        "  case \"$arg\" in email=*) email=\"${arg#email=}\";; esac\n"
        "  previous=\"$arg\"\n"
        "done\n"
        "if [ -n \"$outfile\" ] && [ \"$outfile\" != /dev/null ]; then\n"
        "  printf '%s\\n' '<input name=\"csrf_token\" value=\"fake-csrf\">' > \"$outfile\"\n"
        "  case \"$url\" in\n"
        "    */trips) printf '%s\\n' '<body hx-headers='\"'\"'{\"X-CSRF-Token\": \"page-csrf\"}'\"'\"'>' > \"$outfile\";;\n"
        "    */trips/merge_selected) echo '{\"trip_id\": 3}' > \"$outfile\";;\n"
        "  esac\n"
        "  if [ \"$url\" = 'http://127.0.0.1:8077/login' ]; then\n"
        "    active=$(cat \"$FAKE_ACTIVE_APP\" 2>/dev/null || true)\n"
        "    if { [ \"$active\" = base ] && [ \"${FAKE_MODERN_AUTH:-}\" != 1 ]; } || { [ \"$active\" = candidate ] && [ -f \"$FAKE_LINK_MARKER\" ] "
        "&& [ \"${FAKE_AUTH_FAULT:-}\" != linked-oidc-hidden ]; } "
        "|| [ \"${FAKE_AUTH_FAULT:-}\" = candidate-unlinked-oidc ]; then\n"
        "      printf '%s\\n' '<a href=\"/login/oidc\">OIDC</a>' >> \"$outfile\"\n"
        "    fi\n"
        "  fi\n"
        "fi\n"
        "status=200\n"
        "location=\"\"\n"
        "case \"$url\" in\n"
        "  */signup)\n"
        "    case \"$args\" in *--data-urlencode*) status=303; printf '%s' \"$password\" > \"$FAKE_ORIGINAL_PASSWORD\"; printf '%s' \"$email\" > \"$FAKE_SIGNUP_EMAIL\";; esac\n"
        "    if [ -n \"$headerfile\" ]; then printf '%s\\n' 'HTTP/1.1 303 See Other' 'Location: /' > \"$headerfile\"; fi\n"
        "    ;;\n"
        "  */login/local)\n"
        "    active=$(cat \"$FAKE_ACTIVE_APP\")\n"
        "    original=$(cat \"$FAKE_ORIGINAL_PASSWORD\")\n"
        "    rotated=$(cat \"$FAKE_ROTATED_PASSWORD\" 2>/dev/null || true)\n"
        "    valid=$original\n"
        "    if [ \"$active\" = candidate ] && [ -n \"$rotated\" ]; then valid=$rotated; fi\n"
        "    if [ \"$password\" = \"$valid\" ]; then status=303; else status=401; fi\n"
        "    if [ \"${FAKE_AUTH_FAULT:-}\" = accept-old-after-rotation ] "
        "&& [ \"$active\" = candidate ] && [ \"$password\" = \"$original\" ]; then status=303; fi\n"
        "    if [ \"${FAKE_AUTH_FAULT:-}\" = accept-rotated-after-rollback ] "
        "&& [ \"$active\" = base ] && [ -n \"$rotated\" ] && [ \"$password\" = \"$rotated\" ]; then status=303; fi\n"
        # A session belongs to the versions in force when it was issued.
        "    if [ -n \"$jar\" ]; then cat \"$FAKE_VERSION_READS\" > \"$jar\" 2>/dev/null || true; fi\n"
        "    ;;\n"
        "  http://127.0.0.1:8077/)\n"
        "    case \"$sent\" in\n"
        "      */session-*)\n"
        "        cmp -s \"$sent\" \"$FAKE_VERSION_READS\" || [ \"${FAKE_AUTH_FAULT:-}\" = session-survives ] || status=303\n"
        "        [ \"${FAKE_AUTH_FAULT:-}\" != page-error ] || status=500\n"
        "        [ \"${FAKE_AUTH_FAULT:-}\" != session-ends-with-upgrade ] "
        "|| [ \"$(cat \"$FAKE_ACTIVE_APP\")\" = base ] || status=303\n"
        "        [ \"$status\" != 303 ] || location=http://127.0.0.1:8077/login\n"
        "        [ \"$status:${FAKE_AUTH_FAULT:-}\" != 303:session-sent-elsewhere ] || location=http://127.0.0.1:8077/setup\n"
        "        ;;\n"
        "    esac\n"
        "    ;;\n"
        "  */api/v1/capabilities)\n"
        "    if [ \"${FAKE_AUTH_FAULT:-}\" = \"mobile-off-$(cat \"$FAKE_ACTIVE_APP\")\" ]; then echo '{\"mobile_signin_available\": false}'; "
        "else echo '{\"mobile_signin_available\": true}'; fi\n"
        "    ;;\n"
        "  */api/v1/*)\n"
        "    kind=access; refused=401; code=invalid_token\n"
        "    case \"$url\" in */auth/token) kind=refresh; refused=400; code=invalid_grant;; esac\n"
        "    [ \"${FAKE_AUTH_FAULT:-}\" != \"api-$kind-other-code\" ] || code=invalid_request\n"
        "    tokens=$(printf '%s\\n' \"$args\" | sed -E 's/.*@([^ ]+\\.(header|json)).*/\\1/')\n"
        "    grep -Eq \"issued-at-$(cat \"$FAKE_VERSION_READS\")-\" \"$tokens\" "
        "|| [ \"${FAKE_AUTH_FAULT:-}\" = \"api-$kind-survives\" ] "
        "|| [ \"${FAKE_AUTH_FAULT:-}\" = \"api-$kind-survives-$(cat \"$FAKE_VERSION_READS\")\" ] || status=$refused\n"
        "    [ \"${FAKE_AUTH_FAULT:-}\" != \"api-$kind-always-refused\" ] || status=$refused\n"
        # A refresh error starts after the first restore, past the control.
        "    if [ \"${FAKE_AUTH_FAULT:-}\" = \"api-$kind-error\" ] "
        "&& { [ \"$kind\" = access ] || [ \"$(cat \"$FAKE_VERSION_READS\")\" -gt 1 ]; }; then status=503; fi\n"
        "    [ \"${FAKE_AUTH_FAULT:-}\" != \"api-$kind-ends-with-upgrade\" ] "
        "|| [ \"$(cat \"$FAKE_ACTIVE_APP\")\" = base ] || status=$refused\n"
        # A refresh token works once. Sending a spent one ends the grant.
        "    if [ \"$kind\" = refresh ]; then\n"
        "      if grep -qxFf \"$tokens\" \"$FAKE_SPENT_TOKENS\" 2>/dev/null; then echo reused-token >> \"$FAKE_LOG\"; status=$refused; fi\n"
        "      [ \"$status\" != 200 ] || { cat \"$tokens\"; echo; } >> \"$FAKE_SPENT_TOKENS\"\n"
        "    fi\n"
        "    grant='\"grant-1\"'\n"
        "    [ \"${FAKE_AUTH_FAULT:-}\" != no-grant ] || grant=null\n"
        "    if [ \"${FAKE_AUTH_FAULT:-}\" = new-grant ]; then grant=\"\\\"grant-$(cat \"$FAKE_ACTIVE_APP\")\\\"\"; fi\n"
        "    if [ \"$kind\" = refresh ]; then\n"
        "      issued=\"issued-at-$(cat \"$FAKE_VERSION_READS\")-$$\"\n"
        "      body=\"{\\\"access_token\\\": \\\"$issued\\\", \\\"refresh_token\\\": \\\"$issued\\\"}\"\n"
        "    else body=\"{\\\"grant_id\\\": $grant}\"; fi\n"
        "    [ \"$status\" = 200 ] || body=\"{\\\"error\\\": {\\\"code\\\": \\\"$code\\\"}}\"\n"
        "    case \"$args\" in *' -f '*) [ \"$status\" = 200 ] || exit 22;; esac\n"
        "    if [ -z \"$outfile\" ]; then echo \"$body\"; elif [ \"$outfile\" != /dev/null ]; then echo \"$body\" > \"$outfile\"; fi\n"
        "    ;;\n"
        "  */trips/*)\n"
        "    case \"$args\" in *'X-CSRF-Token: page-csrf'*) status=204;; *) status=403;; esac\n"
        "    printf 'edit|%s\\n' \"${args#*--data-urlencode }\" >> \"$FAKE_LOG\"\n"
        "    [ \"${FAKE_AUTH_FAULT:-}\" != edit-refused ] || status=409\n"
        "    ;;\n"
        "  */setup)\n"
        "    case \"$args\" in *--data-urlencode*) status=303; printf '%s' \"$password\" > \"$FAKE_ORIGINAL_PASSWORD\";; esac\n"
        "    ;;\n"
        "  */ingest)\n"
        "    if [ \"${FAKE_SCHEMA_VERSION:-1}\" -ge 26 ]; then\n"
        "      [ \"$basic\" = odograph_restore:synthetic-restore-secret ] || exit 97\n"
        "      echo ingest-issued-login >> \"$FAKE_LOG\"\n"
        "    fi\n"
        "    count=$(cat \"$FAKE_INGEST_MARKER\" 2>/dev/null || echo 0)\n"
        "    echo $((count + 1)) > \"$FAKE_INGEST_MARKER\"\n"
        "    ;;\n"
        "esac\n"
        "case \"$args\" in\n"
        "  *'-w %{http_code} %{redirect_url} '*) printf '%s %s' \"$status\" \"$location\";;\n"
        "  *'-w \\n%{http_code} '*) printf '\\n%s' \"$status\";;\n"
        "  *'-w %'*) printf '%s' \"$status\";;\n"
        "esac",
    )
    _write_executable(
        bin_dir / "python3",
        "#!/usr/bin/env bash\nset -u\n"
        "if [ \"${1-}\" = - ]; then\n"
        "  program=$(mktemp)\n"
        "  trap 'rm -f \"$program\"' EXIT\n"
        "  cat > \"$program\"\n"
        "  shift\n"
        "  if grep -q 's.bind' \"$program\"; then printf '%s\\n' 55432; exit 0; fi\n"
        f"  {sys.executable!r} \"$program\" \"$@\"\n"
        "  status=$?\n"
        "  rm -f \"$program\"\n"
        "  trap - EXIT\n"
        "  exit \"$status\"\n"
        "fi\n"
        "if [ \"${1-}\" = -c ]; then\n"
        "  case \"${2-}\" in\n"
        "    *secrets.token_hex*) printf '%s\\n' \"$FAKE_OIDC_SECRET\"; exit 0;;\n"
        "    *secrets.token_urlsafe*)\n"
        "      if [ -f \"$FAKE_ORIGINAL_PASSWORD\" ]; then\n"
        "        printf '%s\\n' \"$FAKE_NEW_PASSWORD\"\n"
        "      else\n"
        "        printf '%s\\n' \"$FAKE_OLD_PASSWORD\"\n"
        "      fi\n"
        "      exit 0\n"
        "      ;;\n"
        "  esac\n"
        "fi\n"
        f"exec {sys.executable!r} \"$@\"",
    )
    oidc_secret = "b" * 64
    env = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '/usr/bin:/bin')}",
        "COMPOSE_CMD": compose_cmd,
        "FAKE_LOG": str(log_path),
        "FAKE_OVERRIDE_CAPTURE": str(override_capture),
        "FAKE_INGEST_MARKER": str(tmp_path / "ingested"),
        "FAKE_ACTIVE_APP": str(tmp_path / "active-app"),
        "FAKE_ORIGINAL_PASSWORD": str(tmp_path / "original-password"),
        "FAKE_ROTATED_PASSWORD": str(tmp_path / "rotated-password"),
        "FAKE_LINK_MARKER": str(tmp_path / "linked-identity"),
        "FAKE_OLD_PASSWORD": "original-password-contract",
        "FAKE_NEW_PASSWORD": "rotated-password-contract",
        "FAKE_OIDC_SECRET": oidc_secret,
        "FAKE_AUTH_FAULT": auth_fault,
        "FAKE_MODERN_AUTH": "1" if modern_auth else "",
        "FAKE_SCHEMA_VERSION": "26" if owned_schema else "1",
        "FAKE_DETECTOR_UNSETTLED": "1" if detector_unsettled else "",
        "FAKE_SIGNUP_EMAIL": str(tmp_path / "signup-email"),
        "FAKE_VERSION_READS": str(tmp_path / "version-reads"),
        "FAKE_APP_IMAGE": str(tmp_path / "app-image"),
        "FAKE_DB_CONTAINER": str(tmp_path / "db-container"),
        "FAKE_APP_CONTAINER": str(tmp_path / "app-container"),
        "FAKE_CHECKED_IMAGE": str(tmp_path / "checked-image"),
        "FAKE_SPENT_TOKENS": str(tmp_path / "spent-tokens"),
        "FAKE_ISSUANCE_SCRIPT": str(tmp_path / "issuance.py"),
        "FAKE_DB_EVENTS": str(tmp_path / "db-events"),
        "FAKE_ACTIVE_DB": str(tmp_path / "active-db"),
        "FAKE_INSPECT_EVENTS": str(tmp_path / "inspect-events"),
        "FAKE_DB_UP_EXIT": db_up_failure,
        "FAKE_PROJECT_FILE": str(tmp_path / "project-name"),
        "FAKE_STAGE": str(tmp_path / "stage"),
        "FAKE_LOCK_HOLDER": str(tmp_path / "lock-holder"),
        "FAKE_SEEDED_PLAN": _SEEDED_PLAN,
        "FAKE_ALL_REPLAYED": _ALL_REPLAYED,
        "FAKE_VOLUME_FAILURE": "1" if volume_failure else "",
        "FAKE_UP_EXIT": "42" if fail_up else "0",
        "TMPDIR": str(scratch_root),
    }
    # The drill sets its own project name; only a test may inherit one.
    env.pop("COMPOSE_PROJECT_NAME", None)
    env.update(extra_env or {})
    result = subprocess.run(
        ["bash", str(repo / "scripts" / "upgrade_check.sh"), *args],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    return result, log_path, override_capture, scratch_root


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["--base", "HEAD"], "--base and --candidate are both required"),
        (["--candidate", "HEAD"], "--base and --candidate are both required"),
        (
            ["--base", "HEAD", "--candidate-image", "image:v1.0.0"],
            "--base and --candidate are both required",
        ),
    ],
)
def test_argument_contract_requires_both_source_refs(
    tmp_path, args, message
):
    scripts_dir = tmp_path / "scripts"
    scripts_dir.mkdir()
    script = _write_executable(scripts_dir / "upgrade_check.sh", UPGRADE_SCRIPT.read_text())

    result = subprocess.run(
        ["bash", str(script), *args], capture_output=True, text=True, timeout=10
    )

    assert result.returncode != 0
    assert message in result.stderr


@pytest.mark.parametrize(
    "image",
    [
        "registry.example.test/odograph",
        "registry.example.test/odograph:latest",
        "registry.example.test/odograph:LATEST",
        "registry.example.test/odograph:v1",
        "registry.example.test/odograph:v0.11",
        "registry.example.test/odograph:1.2.3",
        "registry.example.test/odograph:V1.2.3",
        "registry.example.test/odograph:v1.2.3.4",
        "registry.example.test:5000/odograph",
        "registry.example.test/odograph@sha256:1234abcd",
    ],
)
def test_candidate_image_rejects_mutable_or_incomplete_references(tmp_path, image):
    script = _write_executable(tmp_path / "upgrade_check.sh", UPGRADE_SCRIPT.read_text())

    result = subprocess.run(
        [
            "bash",
            str(script),
            "--base",
            "base",
            "--candidate",
            "candidate",
            "--candidate-image",
            image,
        ],
        capture_output=True,
        text=True,
        timeout=10,
    )

    assert result.returncode != 0
    assert "exact release tag (vX.Y.Z) or a full sha256 digest" in result.stderr


def test_help_documents_candidate_tree_and_stable_db_constraint(tmp_path):
    script = _write_executable(tmp_path / "upgrade_check.sh", UPGRADE_SCRIPT.read_text())

    result = subprocess.run(
        ["bash", str(script), "--help"], capture_output=True, text=True, timeout=10
    )

    assert result.returncode == 0
    assert "--candidate-image IMAGE" in result.stderr
    assert "candidate tree supplies Compose and operational scripts" in result.stderr
    assert "exact release" in result.stderr
    assert "rendered db" in result.stderr
    assert "service must be identical" in result.stderr
    assert "--database-image-swap" in result.stderr
    assert "same database identity" in result.stderr


@pytest.mark.parametrize("frontend", ["docker", "podman"])
def test_candidate_image_uses_app_only_override_without_build_and_tears_down(
    tmp_path, frontend
):
    repo, base_ref, candidate_ref = _install_repo(tmp_path)
    image = "registry.example.test/odograph@sha256:" + "a" * 64

    result, log_path, override_capture, scratch_root = _run(
        repo,
        [
            "--base",
            base_ref,
            "--candidate",
            candidate_ref,
            "--candidate-image",
            image,
        ],
        tmp_path,
        frontend=frontend,
        fail_up=False,
    )

    assert result.returncode == 0, result.stderr
    assert override_capture.read_text() == (
        "services:\n"
        "  app:\n"
        f"    image: '{image}'\n"
        "    pull_policy: always\n"
    )
    assert "db:" not in override_capture.read_text()

    lines = log_path.read_text().splitlines()
    assert "http|http://127.0.0.1:8077/setup" in lines
    assert "http|http://127.0.0.1:8077/signup" not in lines
    config_lines = [line for line in lines if line.startswith("compose|") and line.endswith(" config")]
    assert len(config_lines) == 2
    assert "compose.candidate-image.override.yml" not in config_lines[0]
    assert "compose.candidate-image.override.yml" in config_lines[1]
    up_lines = [line for line in lines if " up " in f" {line} "]
    candidate_up = [line for line in up_lines if "compose.candidate-image.override.yml" in line]
    # Once in place, and once on a new volume for the restored archive.
    for db_up, app_up in (candidate_up[:2], candidate_up[2:]):
        assert db_up.endswith(" up -d db")
        assert app_up.endswith(" up -d --no-build --no-deps app")
        assert "--build" not in app_up
    assert not any(line.endswith(" build app") and "compose.candidate-image" in line for line in lines)
    assert any(line.endswith(" down") for line in lines)
    assert "auth|oidc-link|candidate" in lines
    assert "auth|password-reset|candidate" in lines
    assert any(
        "python -m app.manage_account reset-password" in line for line in lines
    )
    assert any("INSERT INTO oidc_identities" in line for line in lines)
    assert not any(line == "http|http://127.0.0.1:8077/login/oidc" for line in lines)
    assert "original local password works" in result.stdout
    assert "candidate schema and offered for sign-in" in result.stdout
    assert "the new password works and the original fails" in result.stdout
    assert "rotated password and candidate-only auth state absent" in result.stdout
    combined_output = result.stdout + result.stderr + log_path.read_text()
    for secret in (
        "original-password-contract",
        "rotated-password-contract",
        "b" * 64,
    ):
        assert secret not in combined_output
    assert list(scratch_root.glob("upgrade_check.*")) == []


def test_candidate_image_accepts_explicit_non_latest_tag(tmp_path):
    repo, base_ref, candidate_ref = _install_repo(tmp_path)

    result, _, override_capture, _ = _run(
        repo,
        [
            "--base",
            base_ref,
            "--candidate",
            candidate_ref,
            "--candidate-image",
            "registry.example.test:5000/odograph:v0.6.0-rc.1",
        ],
        tmp_path,
    )

    assert result.returncode == 42
    assert "v0.6.0-rc.1" in override_capture.read_text()


def test_source_candidate_allows_app_drift_and_uses_build_override(tmp_path):
    repo, base_ref, candidate_ref = _install_repo(tmp_path)

    result, log_path, _, scratch_root = _run(
        repo, ["--base", base_ref, "--candidate", candidate_ref], tmp_path
    )

    assert result.returncode == 42
    assert "db service definitions differ" not in result.stderr
    config_lines = [
        line
        for line in log_path.read_text().splitlines()
        if line.startswith("compose|") and line.endswith(" config")
    ]
    assert len(config_lines) == 2
    assert "compose.build.override.yml" not in config_lines[0]
    assert "compose.build.override.yml" in config_lines[1]
    assert list(scratch_root.glob("upgrade_check.*")) == []


# A base generating INITIAL_ADMIN_SIGNUP=0 must still bootstrap through
# signup: the drill enables it in its own generated .env.
@pytest.mark.parametrize("example_signup", ["1", "0"])
def test_modern_auth_uses_signup_and_modern_rollback_contract(tmp_path, example_signup):
    repo, base_ref, candidate_ref = _install_repo(
        tmp_path, modern_auth=True, example_signup=example_signup,
    )

    result, log_path, _, scratch_root = _run(
        repo,
        ["--base", base_ref, "--candidate", candidate_ref],
        tmp_path,
        fail_up=False,
        modern_auth=True,
    )

    assert result.returncode == 0, result.stderr
    assert "capability-gated /signup flow" in result.stdout
    assert "modern accounts schema" in result.stdout
    http_lines = log_path.read_text().splitlines()
    assert "http|http://127.0.0.1:8077/signup" in http_lines
    assert not any(line.endswith("/setup") for line in http_lines)
    log_text = log_path.read_text()
    assert "to_regclass('accounts') IS NOT NULL" in log_text
    assert "to_regclass('oidc_identities') IS NOT NULL" in log_text
    assert "to_regclass('local_admin') IS NULL" in log_text
    assert "count(*) FROM local_admin" not in log_text
    assert list(scratch_root.glob("upgrade_check.*")) == []


def test_missing_bootstrap_capability_fails_before_http_bootstrap(tmp_path):
    repo, base_ref, candidate_ref = _install_repo(tmp_path, no_bootstrap=True)

    result, log_path, _, scratch_root = _run(
        repo,
        ["--base", base_ref, "--candidate", candidate_ref],
        tmp_path,
        fail_up=False,
    )

    assert result.returncode != 0
    assert "no scriptable administrator bootstrap" in result.stderr
    http_lines = log_path.read_text().splitlines()
    assert not any(line.endswith("/setup") for line in http_lines)
    assert not any(line.endswith("/signup") for line in http_lines)
    assert list(scratch_root.glob("upgrade_check.*")) == []


def _extract_function(source: str, name: str) -> str:
    marker = f"{name}() {{"
    start = source.index(marker)
    brace_start = source.index("{", start)
    depth = 0
    end = brace_start
    for end, char in enumerate(source[brace_start:], start=brace_start):
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                break
    return source[start : end + 1]


def test_env_value_reports_missing_key_and_file(tmp_path):
    source = UPGRADE_SCRIPT.read_text()
    helper = tmp_path / "env-value.sh"
    helper.write_text(
        "#!/usr/bin/env bash\nset -o pipefail\n"
        f"{_extract_function(source, 'env_value')}\n"
        'env_value "$1" MISSING_KEY\n'
    )
    helper.chmod(0o755)
    env_file = tmp_path / "base.env"
    env_file.write_text("POSTGRES_PASSWORD=present\n")

    result = subprocess.run(
        [str(helper), str(env_file)], capture_output=True, text=True, timeout=10
    )

    assert result.returncode != 0
    assert "MISSING_KEY" in result.stderr
    assert str(env_file) in result.stderr


def _manifest_comparison_harness(tmp_path: Path) -> Path:
    # step7_upgrade's manifest comparison is the one under test here (the
    # bug: it compared schema_version, which necessarily changes across a
    # migration-running upgrade). Standing up the full drill's containers
    # just to exercise this comparison would be impractical, so the exact
    # functions it relies on are pulled out of the real script and driven
    # directly against fixture manifests instead.
    source = UPGRADE_SCRIPT.read_text()
    functions = "\n\n".join(
        _extract_function(source, name)
        for name in (
            "step_pass",
            "step_fail",
            "assert_manifests_equal",
            "strip_schema_version_section",
            "assert_data_manifests_equal",
        )
    )
    script = tmp_path / "compare.sh"
    script.write_text(
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        'SCRATCH="$1"\n'
        'A="$2"\n'
        'B="$3"\n'
        'DESC="$4"\n\n'
        f"{functions}\n\n"
        'assert_data_manifests_equal "$A" "$B" "$DESC"\n'
    )
    script.chmod(0o755)
    return script


@pytest.mark.parametrize(
    "version,override,success,ingested",
    [
        (25, {}, True, False),
        (26, {}, True, True),
        (26, {"VERIFY_EXIT": "7"}, False, False),
        (26, {"CREDENTIAL_COUNT": "0"}, False, False),
        (26, {"INGEST_EXIT": "7"}, False, True),
        (26, {"SKIP_POINT": "1"}, False, True),
    ],
)
def test_ownership_upgrade_checks_contract_and_existing_tracker(
    tmp_path, version, override, success, ingested,
):
    source = UPGRADE_SCRIPT.read_text()
    functions = "\n\n".join(
        _extract_function(source, name)
        for name in ("step_pass", "step_fail", "verify_ownership_upgrade")
    )
    log = tmp_path / "checks.log"
    count = tmp_path / "points"
    count.write_text("1\n")
    script = tmp_path / "ownership-check.sh"
    script.write_text(
        "#!/usr/bin/env bash\nset -euo pipefail\n"
        'ADMIN_EMAIL=development@localhost.invalid\n'
        'BASE_SCHEMA_VERSION=25\n'
        'INGEST_USERNAME=owntracks\n'
        'POSTRESTORE_DEVICE=existing-phone\n'
        'INGEST_PASSWORD=synthetic\n'
        'compose_dir() { printf "%s\\n" "$*" >> "$CHECK_LOG"; return "${VERIFY_EXIT:-0}"; }\n'
        'db_query() { printf "%s\\n" "${CREDENTIAL_COUNT:-1}"; }\n'
        'count_points() { cat "$POINTS"; }\n'
        'ingest_one_point() {\n'
        '  echo ingest >> "$CHECK_LOG"\n'
        '  if [ "${SKIP_POINT:-0}" != 1 ]; then echo 2 > "$POINTS"; fi\n'
        '  return "${INGEST_EXIT:-0}"\n'
        '}\n'
        f'{functions}\nverify_ownership_upgrade candidate "$1"\n'
    )
    script.chmod(0o755)
    result = subprocess.run(
        [str(script), str(version)], capture_output=True, text=True, timeout=10,
        env={**os.environ, "CHECK_LOG": str(log), "POINTS": str(count), **override},
    )

    assert (result.returncode == 0) is success, result.stderr
    calls = log.read_text().splitlines() if log.exists() else []
    assert ("ingest" in calls) is ingested
    if version < 26:
        assert calls == []
    else:
        assert calls[0] == "candidate exec -T app python -m app.application_roles verify"


def test_data_manifest_comparison_ignores_schema_version_drift(tmp_path):
    script = _manifest_comparison_harness(tmp_path)
    scratch = tmp_path / "scratch"
    scratch.mkdir()

    common_data = "== administrator ==\nadmin@example.test\n== vehicles ==\ncar\n"
    manifest_a = tmp_path / "manifest-a.txt"
    manifest_b = tmp_path / "manifest-b.txt"
    manifest_a.write_text("== schema_version ==\n18\n" + common_data)
    manifest_b.write_text("== schema_version ==\n19\n" + common_data)

    result = subprocess.run(
        ["bash", str(script), str(scratch), str(manifest_a), str(manifest_b), "schema-only-diff"],
        capture_output=True,
        text=True,
        timeout=10,
    )

    assert result.returncode == 0, result.stderr
    assert "[PASS] schema-only-diff" in result.stdout


def test_data_manifest_comparison_still_fails_on_data_drift(tmp_path):
    script = _manifest_comparison_harness(tmp_path)
    scratch = tmp_path / "scratch"
    scratch.mkdir()

    manifest_a = tmp_path / "manifest-a.txt"
    manifest_b = tmp_path / "manifest-b.txt"
    manifest_a.write_text("== schema_version ==\n18\n== vehicles ==\ncar\n")
    manifest_b.write_text("== schema_version ==\n19\n== vehicles ==\ntruck\n")

    result = subprocess.run(
        ["bash", str(script), str(scratch), str(manifest_a), str(manifest_b), "data-diff"],
        capture_output=True,
        text=True,
        timeout=10,
    )

    assert result.returncode != 0
    assert "manifest mismatch (data-diff)" in result.stderr
    assert "-car" in result.stderr
    assert "+truck" in result.stderr


EXACT_ROW_TABLES = (
    "trips", "points", "stays", "places", "tag_rules", "vehicles", "expenses",
    "odometer_readings", "trip_boundary_overrides",
)


def _intended_differences_block(source: str) -> str:
    match = re.search(
        r"^EXACT_ROW_ADDITIONS_AFTER_SCHEMA=\d+\nINTENDED_DIFFERENCES=\(\n.*?^\)$",
        source, re.MULTILINE | re.DOTALL,
    )
    assert match, "upgrade_check.sh must define the list of intended differences"
    return match.group(0)


def _defaulted_additions() -> tuple[int, list[tuple[str, str, str, int]]]:
    block = _intended_differences_block(UPGRADE_SCRIPT.read_text())
    floor = int(re.search(r"EXACT_ROW_ADDITIONS_AFTER_SCHEMA=(\d+)", block).group(1))
    entries = [
        (table, column, default, int(since))
        for table, column, since, default in re.findall(
            r'^\s+"[^"|]+\|(\w+)\.(\w+)\|new-default\|(\d+)\|([^"|]+)"$', block, re.MULTILINE
        )
    ]
    return floor, entries


_ALTER_TABLE_STATEMENT = re.compile(
    r"\bALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?(?:ONLY\s+)?(?:public\.)?\"?(\w+)\"?\s+(.*?);",
    re.IGNORECASE | re.DOTALL,
)
_ADD_COLUMN_CLAUSE = re.compile(
    r"\bADD\s+(?:COLUMN\s+)?(?:IF\s+NOT\s+EXISTS\s+)?\"?(\w+)\"?(.*?)(?=,\s*(?:ADD|ALTER|DROP)\b|$)",
    re.IGNORECASE | re.DOTALL,
)
_TABLE_CONSTRAINT_WORDS = {"CONSTRAINT", "PRIMARY", "UNIQUE", "CHECK", "FOREIGN", "EXCLUDE"}


def _not_null_defaulted_additions(sql: str) -> set[tuple[str, str]]:
    sql = re.sub(r"--[^\n]*", "", sql)
    found = set()
    for table, body in _ALTER_TABLE_STATEMENT.findall(sql):
        for column, definition in _ADD_COLUMN_CLAUSE.findall(body):
            if column.upper() in _TABLE_CONSTRAINT_WORDS:
                continue
            if re.search(r"\bNOT\s+NULL\b", definition, re.IGNORECASE) and re.search(
                r"\bDEFAULT\b", definition, re.IGNORECASE
            ):
                found.add((table.lower(), column.lower()))
    return found


@pytest.mark.parametrize(
    "sql,expected",
    [
        ("ALTER TABLE public.trips ADD COLUMN a bigint NOT NULL DEFAULT 1;", {("trips", "a")}),
        ("alter table trips\n    add column a boolean default false not null;", {("trips", "a")}),
        ("ALTER TABLE trips ADD COLUMN a int NOT NULL DEFAULT 0\n    CHECK (a >= 0);", {("trips", "a")}),
        (
            "ALTER TABLE points ADD COLUMN IF NOT EXISTS a numeric(8,4) DEFAULT 0 NOT NULL,\n"
            "    ADD COLUMN b text,\n    ADD c int NOT NULL DEFAULT 2;",
            {("points", "a"), ("points", "c")},
        ),
        ("ALTER TABLE trips ADD COLUMN a text; -- NOT NULL DEFAULT later", set()),
        ("ALTER TABLE trips ADD COLUMN a text NOT NULL;", set()),
        ("ALTER TABLE trips ADD CONSTRAINT c CHECK (x IS NOT NULL);", set()),
    ],
)
def test_migration_scan_recognizes_not_null_defaulted_additions(sql, expected):
    assert _not_null_defaulted_additions(sql) == expected


def test_defaulted_addition_list_names_real_later_migrations():
    floor, entries = _defaulted_additions()

    assert entries
    for table, column, _default, since in entries:
        assert table in EXACT_ROW_TABLES, table
        assert since > floor, (table, column)
        migration = next((REPO_ROOT / "migrations").glob(f"{since:03d}_*.sql"))
        assert (table, column) in _not_null_defaulted_additions(migration.read_text())


def test_every_later_not_null_defaulted_exact_row_addition_is_listed():
    floor, entries = _defaulted_additions()
    listed = {(table, column) for table, column, _default, _since in entries}
    missing = []
    for path in sorted((REPO_ROOT / "migrations").glob("*.sql")):
        if int(path.name.split("_", 1)[0]) <= floor:
            continue
        for table, column in sorted(_not_null_defaulted_additions(path.read_text())):
            if table in EXACT_ROW_TABLES and (table, column) not in listed:
                missing.append(f"{path.name}: {table}.{column}")

    assert not missing, (
        "migrations add NOT NULL defaulted columns to upgrade drill exact-row tables; "
        "add each to INTENDED_DIFFERENCES in scripts/upgrade_check.sh as "
        f"'area|table.column|new-default|migration|default': {missing}"
    )


def test_defaulted_addition_floor_is_shared_by_every_drill_base():
    floor, _entries = _defaulted_additions()
    bases = json.loads((REPO_ROOT / "scripts" / "upgrade_drill_bases.json").read_text())
    schemas = {}
    for base in bases:
        listing = subprocess.run(
            ["git", "ls-tree", "--name-only", f"{base}^{{commit}}", "migrations/"],
            cwd=REPO_ROOT, capture_output=True, text=True,
        )
        if listing.returncode != 0:
            pytest.skip(f"release tag {base} is not available in this checkout")
        schemas[base] = {int(Path(name).name.split("_", 1)[0])
                         for name in listing.stdout.splitlines() if name.endswith(".sql")}

    # A base without every migration up to the floor could miss columns.
    missing = {base: set(range(1, floor + 1)) - schema for base, schema in schemas.items()}
    assert not any(missing.values()), (floor, missing)


def test_current_defaulted_additions_are_the_trip_geocode_and_snap_columns():
    _floor, entries = _defaulted_additions()

    assert entries == [
        ("trips", "geocode_generation", "1", 41),
        ("trips", "snap_capacity_needed_bytes", "0", 42),
    ]


def _bash_with_functions(tmp_path: Path, name: str, functions: tuple[str, ...], body: str) -> Path:
    source = UPGRADE_SCRIPT.read_text()
    script = tmp_path / name
    script.write_text(
        "#!/usr/bin/env bash\nset -euo pipefail\n"
        f"{_intended_differences_block(source)}\n\n"
        + "\n\n".join(_extract_function(source, function) for function in functions)
        + f"\n\n{body}\n"
    )
    script.chmod(0o755)
    return script


@pytest.mark.parametrize(
    "table,base_schema,expected",
    [
        ("trips", 25, "ARRAY['account_id', 'tracking_device_id', 'geocode_generation', 'snap_capacity_needed_bytes']"),
        ("trips", 41, "ARRAY['account_id', 'tracking_device_id', 'snap_capacity_needed_bytes']"),
        ("trips", 42, "ARRAY['account_id', 'tracking_device_id']"),
        ("points", 25, "ARRAY['account_id', 'tracking_device_id']"),
    ],
)
def test_exact_row_keys_drop_listed_columns_only_when_the_base_predates_them(
    tmp_path, table, base_schema, expected,
):
    script = _bash_with_functions(
        tmp_path, "keys.sh", ("exact_row_dropped_keys",),
        'BASE_SCHEMA_VERSION="$1"\nexact_row_dropped_keys "$2"',
    )

    result = subprocess.run(
        [str(script), str(base_schema), table], capture_output=True, text=True, timeout=10
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout == expected


# Emulates just enough of psql for capture_manifest: exact-row queries apply
# the requested key removal and null stripping to fixture rows.
_FAKE_EXACT_ROW_DB = r"""
import json
import re
import sys

side, sql = sys.argv[1], sys.argv[2]
rows = json.loads(open(sys.argv[3]).read())[side]
match = re.fullmatch(
    r"SELECT jsonb_strip_nulls\(to_jsonb\(t\) - ARRAY\[(.*)\]\) FROM (\w+) t ORDER BY id", sql
)
if match:
    dropped = set(re.findall(r"'(\w+)'", match.group(1)))
    for row in rows.get(match.group(2), []):
        kept = {k: v for k, v in row.items() if k not in dropped and v is not None}
        print(json.dumps(kept, sort_keys=True))
elif "schema_migrations" in sql:
    print(25 if side == "base" else 44)
else:
    print("same")
"""


def _compare_exact_trip_rows(
    tmp_path: Path, base_trip: dict, candidate_trip: dict
) -> subprocess.CompletedProcess:
    fixture = tmp_path / "rows.json"
    fixture.write_text(json.dumps(
        {"base": {"trips": [base_trip]}, "candidate": {"trips": [candidate_trip]}}
    ))
    fake_db = tmp_path / "fake_db.py"
    fake_db.write_text(_FAKE_EXACT_ROW_DB)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    script = _bash_with_functions(
        tmp_path,
        "exact-rows.sh",
        (
            "step_pass", "step_fail", "schema_version", "administrator_email",
            "exact_row_dropped_keys", "capture_manifest", "assert_manifests_equal",
            "strip_schema_version_section", "assert_data_manifests_equal",
        ),
        'SCRATCH="$1"\nBASE_SCHEMA_VERSION=25\n'
        f'db_query() {{ {sys.executable!r} {str(fake_db)!r} "$1" "$2" {str(fixture)!r}; }}\n'
        'append_trip_record() { :; }\n'
        'capture_manifest base "$SCRATCH/base.txt"\n'
        'capture_manifest candidate "$SCRATCH/candidate.txt"\n'
        'assert_data_manifests_equal "$SCRATCH/base.txt" "$SCRATCH/candidate.txt" exact-rows',
    )
    return subprocess.run(
        [str(script), str(scratch)], capture_output=True, text=True, timeout=20
    )


_BASE_TRIP = {"id": 1, "distance_m": 1200.5, "start_place_id": 3, "notes": None}


def test_exact_row_comparison_accepts_documented_defaulted_additions(tmp_path):
    candidate = {
        **_BASE_TRIP, "account_id": 7, "tracking_device_id": 2, "geocode_generation": 1,
        "snap_capacity_needed_bytes": 0, "snap_attempted_at": None,
    }

    result = _compare_exact_trip_rows(tmp_path, _BASE_TRIP, candidate)

    assert result.returncode == 0, result.stderr
    assert "[PASS] exact-rows" in result.stdout


@pytest.mark.parametrize(
    "change",
    [{"distance_m": 1300.0}, {"start_place_id": 4}, {"imported": False}],
    ids=["preserved-value", "preserved-reference", "unlisted-not-null-column"],
)
def test_exact_row_comparison_still_fails_on_preserved_or_unlisted_drift(tmp_path, change):
    candidate = {
        **_BASE_TRIP, "geocode_generation": 1, "snap_capacity_needed_bytes": 0, **change,
    }

    result = _compare_exact_trip_rows(tmp_path, _BASE_TRIP, candidate)

    assert result.returncode != 0
    assert "manifest mismatch (exact-rows)" in result.stderr
    assert f'"{next(iter(change))}"' in result.stderr


@pytest.mark.parametrize(
    "base_schema,version,mismatched,success,checked",
    [
        (25, 44, "0", True, ["geocode_generation", "snap_capacity_needed_bytes"]),
        (25, 41, "0", True, ["geocode_generation"]),
        (41, 44, "0", True, ["snap_capacity_needed_bytes"]),
        (25, 40, "3", True, []),
        (42, 44, "3", True, []),
        (25, 44, "3", False, ["geocode_generation"]),
    ],
)
def test_upgraded_rows_must_hold_defaulted_addition_values(
    tmp_path, base_schema, version, mismatched, success, checked,
):
    log = tmp_path / "queries.log"
    script = _bash_with_functions(
        tmp_path, "defaults.sh", ("step_pass", "step_fail", "verify_defaulted_additions"),
        'BASE_SCHEMA_VERSION="$1"\n'
        'db_query() { printf "%s|%s\\n" "$1" "$2" >> "$QUERY_LOG"; printf "%s\\n" "$MISMATCHED"; }\n'
        'verify_defaulted_additions candidate "$2"',
    )

    result = subprocess.run(
        [str(script), str(base_schema), str(version)], capture_output=True, text=True,
        timeout=10, env={**os.environ, "QUERY_LOG": str(log), "MISMATCHED": mismatched},
    )

    assert (result.returncode == 0) is success, result.stderr
    queries = log.read_text().splitlines() if log.exists() else []
    assert all(q.startswith("candidate|SELECT count(*) FILTER (WHERE ") for q in queries)
    assert [q.split(" IS DISTINCT FROM ")[0].rsplit(" ", 1)[1] for q in queries] == checked
    if not success:
        assert "3 trips row(s) do not hold the geocode_generation default (1)" in result.stderr
    elif checked:
        assert "[PASS] step 7a: upgraded rows hold the defaults of added columns" in result.stdout
    else:
        assert result.stdout == ""


def test_keep_teardown_message_reports_project_patterns_without_unbound_variable(
    tmp_path,
):
    repo, base_ref, candidate_ref = _install_repo(tmp_path)

    result, _, _, scratch_root = _run(
        repo,
        ["--base", base_ref, "--candidate", candidate_ref, "--keep"],
        tmp_path,
    )

    assert "unbound variable" not in result.stderr
    assert "--keep given: leaving containers/volumes/scratch in place" in result.stdout

    match = re.search(r"^  project:\s+(\S+)$", result.stdout, re.MULTILINE)
    assert match, result.stdout
    project = match.group(1)
    assert f"'{project}-app:*'/'{project}_app:*' (docker)," in result.stdout
    assert list(scratch_root.glob("upgrade_check.*")) != []


def test_source_candidate_refuses_db_service_drift_before_up(tmp_path):
    repo, base_ref, candidate_ref = _install_repo(
        tmp_path, candidate_db_image="db:changed"
    )

    result, log_path, _, scratch_root = _run(
        repo, ["--base", base_ref, "--candidate", candidate_ref], tmp_path
    )

    assert result.returncode != 0
    assert "rendered db service definitions differ" in result.stderr
    assert "release-specific operations migration plan" in result.stderr
    assert not any(" up " in f" {line} " for line in log_path.read_text().splitlines())
    assert any(line.endswith(" down") for line in log_path.read_text().splitlines())
    assert list(scratch_root.glob("upgrade_check.*")) == []


def test_database_image_migration_rejects_non_image_db_service_drift(tmp_path):
    repo, base_ref, candidate_ref = _install_repo_with_db_service_drift(tmp_path)

    result, log_path, _, scratch_root = _run(
        repo,
        [
            "--base",
            base_ref,
            "--candidate",
            candidate_ref,
            "--database-image-migration",
        ],
        tmp_path,
        fail_up=False,
    )

    assert result.returncode != 0
    assert "database-image-migration" in result.stderr
    assert "db" in result.stderr.lower()
    assert "image" in result.stderr.lower()
    log_text = log_path.read_text() if log_path.exists() else ""
    assert not any(" up " in f" {line} " for line in log_text.splitlines())
    assert list(scratch_root.glob("upgrade_check.*")) == []


@pytest.mark.parametrize("frontend", ["docker", "podman"])
def test_database_image_migration_rebuilds_db_and_rolls_back_to_original_image(
    tmp_path, frontend,
):
    repo, base_ref, candidate_ref = _install_repo(
        tmp_path, candidate_db_image="db:native"
    )

    result, log_path, _, scratch_root = _run(
        repo,
        [
            "--base",
            base_ref,
            "--candidate",
            candidate_ref,
            "--database-image-migration",
        ],
        tmp_path,
        fail_up=False,
        frontend=frontend,
    )

    assert result.returncode == 0, result.stderr
    assert (tmp_path / "db-events").read_text().splitlines() == [
        "base",
        "base",
        "candidate",
        "base",
        "candidate",
    ]
    inspect_events = (tmp_path / "inspect-events").read_text().splitlines()
    assert "base-image-id" in inspect_events
    assert "candidate-image-id" in inspect_events
    assert inspect_events.index("base-image-id") < inspect_events.index("candidate-image-id")
    assert inspect_events.index("candidate-image-id") < len(inspect_events) - 1
    assert inspect_events[-1] == "base-image-id"

    compose_lines = log_path.read_text().splitlines()
    candidate_db_up = [
        index
        for index, line in enumerate(compose_lines)
        if "/cand/" in line and " up " in f" {line} " and " db" in line
    ]
    assert len(candidate_db_up) == 2
    assert any(
        index < candidate_db_up[0]
        and "/base/" in line
        and " down" in f" {line} "
        for index, line in enumerate(compose_lines)
    )
    assert any(
        index > candidate_db_up[0]
        and "/base/" in line
        and " up " in f" {line} "
        and " db" in line
        for index, line in enumerate(compose_lines)
    )
    assert "step 7" in result.stdout
    assert "step 8" in result.stdout
    assert list(scratch_root.glob("upgrade_check.*")) == []


def test_database_migration_rejects_unchanged_image_before_startup(tmp_path):
    repo, base_ref, candidate_ref = _install_repo(tmp_path)
    result, log, _, _ = _run(
        repo, ["--base", base_ref, "--candidate", candidate_ref, "--database-image-migration"],
        tmp_path, fail_up=False,
    )
    assert result.returncode != 0
    assert "requires a changed db image" in result.stderr
    assert " up " not in log.read_text()


def test_database_migration_stops_if_old_volume_cannot_be_removed(tmp_path):
    repo, base_ref, candidate_ref = _install_repo(tmp_path, candidate_db_image="db:native")
    result, log, _, _ = _run(
        repo, ["--base", base_ref, "--candidate", candidate_ref, "--database-image-migration"],
        tmp_path, fail_up=False, volume_failure=True,
    )
    assert result.returncode != 0
    assert "refusing to reuse" in result.stderr
    assert not any("/cand/" in line and " up " in line for line in log.read_text().splitlines())


def test_database_image_migration_fails_closed_when_candidate_db_cannot_start(
    tmp_path,
):
    repo, base_ref, candidate_ref = _install_repo(
        tmp_path, candidate_db_image="db:native"
    )

    result, log_path, _, scratch_root = _run(
        repo,
        [
            "--base",
            base_ref,
            "--candidate",
            candidate_ref,
            "--database-image-migration",
        ],
        tmp_path,
        fail_up=False,
        db_up_failure="73",
    )

    assert result.returncode != 0
    assert "step 7" in result.stderr
    assert "candidate" in result.stderr.lower()
    assert (tmp_path / "db-events").read_text().splitlines() == [
        "base",
        "base",
        "candidate",
    ]
    assert not any(
        "/cand/" in line and " up " in f" {line} " and " app" in line
        for line in log_path.read_text().splitlines()
    )
    assert list(scratch_root.glob("upgrade_check.*")) == []


def _swap_args(base_ref: str, candidate_ref: str, *extra: str) -> list[str]:
    return ["--base", base_ref, "--candidate", candidate_ref, "--database-image-swap", *extra]


def _identity_probes(log_path: Path) -> list[str]:
    return [line for line in log_path.read_text().splitlines() if line.startswith("identity|")]


@pytest.mark.parametrize("first", ["--database-image-swap", "--database-image-migration"])
def test_database_image_modes_are_mutually_exclusive(tmp_path, first):
    repo, base_ref, candidate_ref = _install_repo(tmp_path, candidate_db_image="db:native")
    second = ({"--database-image-swap", "--database-image-migration"} - {first}).pop()

    result, log_path, _, _ = _run(
        repo, ["--base", base_ref, "--candidate", candidate_ref, first, second], tmp_path,
        fail_up=False,
    )

    assert result.returncode != 0
    assert "mutually exclusive" in result.stderr
    assert not log_path.exists()


@pytest.mark.parametrize("db_flag", ["--database-image-swap", "--database-image-migration"])
@pytest.mark.parametrize("image_only_first", [True, False])
def test_image_only_excludes_the_database_image_modes(tmp_path, db_flag, image_only_first):
    repo, base_ref, candidate_ref = _install_repo(tmp_path, candidate_db_image="db:native")
    flags = ["--image-only", db_flag] if image_only_first else [db_flag, "--image-only"]

    result, log_path, _, _ = _run(
        repo, ["--base", base_ref, "--candidate", candidate_ref, *flags], tmp_path,
        fail_up=False,
    )

    assert result.returncode != 0
    assert f"--image-only and {db_flag} are mutually exclusive" in result.stderr
    assert not log_path.exists()


def test_help_documents_image_only_mode(tmp_path):
    script = _write_executable(tmp_path / "upgrade_check.sh", UPGRADE_SCRIPT.read_text())

    result = subprocess.run(
        ["bash", str(script), "--help"], capture_output=True, text=True, timeout=10
    )

    assert result.returncode == 0
    assert "--database-image-swap | --image-only]" in result.stderr
    assert "keep the base compose.yaml and .env" in result.stderr
    assert "change only the app image" in result.stderr


# A candidate whose own compose.yaml changes the db service still upgrades in
# image-only mode: the install keeps the base compose.yaml, so no db mode applies.
@pytest.mark.parametrize("candidate_image", ["", "registry.example.test/odograph@sha256:" + "a" * 64])
def test_image_only_keeps_the_base_install_and_changes_only_the_app_image(
    tmp_path, candidate_image
):
    repo, base_ref, candidate_ref = _install_repo(tmp_path, candidate_db_image="db:native")
    args = ["--base", base_ref, "--candidate", candidate_ref, "--image-only"]
    if candidate_image:
        args += ["--candidate-image", candidate_image]
    capture = tmp_path / "install"

    result, log_path, override_capture, scratch_root = _run(
        repo, args, tmp_path, fail_up=False,
        extra_env={"FAKE_INSTALL_CAPTURE": str(capture)},
    )

    assert result.returncode == 0, result.stderr
    base_install = (tmp_path / "install-base").read_text()
    assert (tmp_path / "install-candidate").read_text() == base_install
    assert "image: db:stable" in base_install
    assert "APP_MARKER: base" in base_install
    assert "OIDC_CLIENT_ID=upgrade-drill-client" in base_install
    assert "image-only: candidate stage uses the base" in result.stdout
    assert "step 1: base/candidate rendered db service definitions match" in result.stdout
    assert "keeps the base compose.yaml and .env byte-for-byte" in result.stdout
    assert "step 8a: rollback restored" in result.stdout
    assert "mode:      image-only" in result.stdout
    assert _identity_probes(log_path) == []

    lines = log_path.read_text().splitlines()
    candidate_up = [
        line for line in lines if "/cand/" in line and " up " in f" {line} "
    ]
    # Once in place, and once on a new volume for the restored archive.
    for db_up, app_up in (candidate_up[:2], candidate_up[2:]):
        assert db_up.endswith(" up -d db")
        if candidate_image:
            assert "compose.candidate-image.override.yml" in app_up
            assert app_up.endswith(" up -d --no-build --no-deps app")
            assert f"image: '{candidate_image}'" in override_capture.read_text()
        else:
            assert "compose.build.override.yml" in app_up
            assert app_up.endswith(" up -d --build --no-deps app")
    assert list(scratch_root.glob("upgrade_check.*")) == []


@pytest.mark.parametrize("drifted", ["compose.yaml", ".env"])
def test_image_only_install_check_fails_on_any_install_drift(tmp_path, drifted):
    base_dir = tmp_path / "base"
    cand_dir = tmp_path / "cand"
    for directory in (base_dir, cand_dir):
        directory.mkdir()
        (directory / "compose.yaml").write_text("services: {}\n")
        (directory / ".env").write_text("POSTGRES_PASSWORD=fake\n")
    script = _bash_with_functions(
        tmp_path, "image-only-install.sh",
        ("step_pass", "step_fail", "assert_image_only_install"),
        f"BASE_DIR={str(base_dir)!r}\nCAND_DIR={str(cand_dir)!r}\nassert_image_only_install",
    )

    result = subprocess.run([str(script)], capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    assert "byte-for-byte" in result.stdout

    with (cand_dir / drifted).open("a") as handle:
        handle.write("# drift\n")
    result = subprocess.run([str(script)], capture_output=True, text=True, timeout=10)
    assert result.returncode != 0
    assert f"image-only candidate {drifted} differs" in result.stderr


def test_database_image_swap_rejects_a_different_identity_before_startup(tmp_path):
    repo, base_ref, candidate_ref = _install_repo(tmp_path, candidate_db_image="db:native")

    result, log_path, _, scratch_root = _run(
        repo, _swap_args(base_ref, candidate_ref), tmp_path, fail_up=False,
        extra_env={"FAKE_IDENTITY_DIFFERS": "1"},
    )

    assert result.returncode != 0
    assert "requires the same database identity" in result.stderr
    assert "postgresql=16.15" in result.stderr
    assert "postgresql=16.16" in result.stderr
    assert "needs --database-image-migration" in result.stderr
    assert _identity_probes(log_path) == ["identity|db:stable|podman", "identity|db:native|podman"]
    assert not any(" up " in f" {line} " for line in log_path.read_text().splitlines())
    assert list(scratch_root.glob("upgrade_check.*")) == []


@pytest.mark.parametrize("failing", ["db:stable", "db:native"])
def test_database_image_swap_fails_closed_when_an_identity_cannot_be_read(tmp_path, failing):
    repo, base_ref, candidate_ref = _install_repo(tmp_path, candidate_db_image="db:native")

    result, log_path, _, _ = _run(
        repo, _swap_args(base_ref, candidate_ref), tmp_path, fail_up=False,
        extra_env={"FAKE_IDENTITY_FAIL_IMAGE": failing},
    )

    side = "base" if failing == "db:stable" else "candidate"
    assert result.returncode != 0
    assert f"could not determine the database identity of the {side} image {failing}" in result.stderr
    assert not any(" up " in f" {line} " for line in log_path.read_text().splitlines())


def test_database_image_swap_rejects_unchanged_image_before_startup(tmp_path):
    repo, base_ref, candidate_ref = _install_repo(tmp_path)

    result, log_path, _, _ = _run(repo, _swap_args(base_ref, candidate_ref), tmp_path, fail_up=False)

    assert result.returncode != 0
    assert "--database-image-swap requires a changed db image" in result.stderr
    assert _identity_probes(log_path) == []
    assert " up " not in log_path.read_text()


def test_database_image_swap_rejects_non_image_db_service_drift(tmp_path):
    repo, base_ref, candidate_ref = _install_repo_with_db_service_drift(tmp_path)

    result, log_path, _, scratch_root = _run(
        repo, _swap_args(base_ref, candidate_ref), tmp_path, fail_up=False
    )

    assert result.returncode != 0
    assert "--database-image-swap permits only the rendered db image change" in result.stderr
    assert "POSTGRES_USER" in result.stderr
    assert _identity_probes(log_path) == []
    assert not any(" up " in f" {line} " for line in log_path.read_text().splitlines())
    assert list(scratch_root.glob("upgrade_check.*")) == []


@pytest.mark.parametrize("frontend", ["docker", "podman"])
@pytest.mark.parametrize("candidate_image", ["", "registry.example.test/odograph@sha256:" + "a" * 64])
def test_database_image_swap_upgrades_and_rolls_back_on_the_same_volume(
    tmp_path, frontend, candidate_image,
):
    repo, base_ref, candidate_ref = _install_repo(tmp_path, candidate_db_image="db:native")
    extra = ("--candidate-image", candidate_image) if candidate_image else ()

    result, log_path, _, scratch_root = _run(
        repo, _swap_args(base_ref, candidate_ref, *extra), tmp_path,
        fail_up=False, frontend=frontend,
    )

    assert result.returncode == 0, result.stderr
    lines = log_path.read_text().splitlines()
    assert _identity_probes(log_path) == [
        f"identity|db:stable|{frontend}", f"identity|db:native|{frontend}",
    ]
    first_up = next(i for i, line in enumerate(lines) if " up " in f" {line} ")
    assert all(i < first_up for i, line in enumerate(lines) if line.startswith("identity|"))
    # Base install, fresh restore, candidate on the same volume, base back on
    # that volume, then the standard fresh-volume rollback and the restore into
    # a fresh candidate install.
    assert (tmp_path / "db-events").read_text().splitlines() == [
        "base", "base", "candidate", "base", "base", "candidate",
    ]
    assert (tmp_path / "inspect-events").read_text().splitlines() == [
        "base-image-id", "candidate-image-id", "base-image-id", "base-image-id",
    ]
    db_ups = [
        i for i, line in enumerate(lines)
        if line.startswith("compose|") and " up " in f" {line} " and " db" in line
    ]
    candidate_db_up, swap_back_up, fresh_rollback_up = db_ups[2], db_ups[3], db_ups[4]
    assert "/cand/" in lines[candidate_db_up]
    assert "/base/" in lines[swap_back_up]
    assert any(
        "/base/" in lines[i] and lines[i].endswith(" down")
        for i in range(db_ups[1], candidate_db_up)
    )
    assert any(
        "/cand/" in lines[i] and lines[i].endswith(" down")
        for i in range(candidate_db_up, swap_back_up)
    )
    # No volume is listed or removed between the swap and the swap back.
    assert not any(
        line.startswith("runtime|") and "|volume " in line
        for line in lines[db_ups[1] + 1:swap_back_up]
    )
    assert any(
        line.startswith("runtime|") and "|volume ls" in line
        for line in lines[swap_back_up:fresh_rollback_up]
    )
    app_up = [i for i, line in enumerate(lines) if "/cand/" in line and " up " in f" {line} " and line.endswith(" app")]
    assert len(app_up) == 2 and candidate_db_up < app_up[0] < swap_back_up < db_ups[5] < app_up[1]
    if candidate_image:
        assert lines[app_up[0]].endswith(" up -d --no-build --no-deps app")
    children = [line for line in lines if line.startswith("child|")]
    assert len(children) == 8
    assert "same database identity (postgresql=16.15" in result.stdout
    assert "step 7a: candidate db image on the existing volume serves the same data" in result.stdout
    assert "step 8: db on the existing volume uses the original base image again" in result.stdout
    assert "serves the candidate's data unchanged" in result.stdout
    assert "step 8a: rollback restored the prior release" in result.stdout
    assert "db image mode: swap" in result.stdout
    assert list(scratch_root.glob("upgrade_check.*")) == []


def test_database_image_swap_fails_closed_when_candidate_db_cannot_start(tmp_path):
    repo, base_ref, candidate_ref = _install_repo(tmp_path, candidate_db_image="db:native")

    result, log_path, _, scratch_root = _run(
        repo, _swap_args(base_ref, candidate_ref), tmp_path, fail_up=False, db_up_failure="73",
    )

    assert result.returncode != 0
    assert "step 7: candidate-image db failed to start on the existing volume" in result.stderr
    assert (tmp_path / "db-events").read_text().splitlines() == ["base", "base", "candidate"]
    assert not any(
        "/cand/" in line and " up " in f" {line} " and " app" in line
        for line in log_path.read_text().splitlines()
    )
    assert list(scratch_root.glob("upgrade_check.*")) == []


def test_database_image_swap_fails_closed_when_versions_change_on_the_volume(tmp_path):
    repo, base_ref, candidate_ref = _install_repo(tmp_path, candidate_db_image="db:native")

    result, log_path, _, _ = _run(
        repo, _swap_args(base_ref, candidate_ref), tmp_path, fail_up=False,
        extra_env={"FAKE_CANDIDATE_DB_VERSIONS": "PostgreSQL 16.16|POSTGIS=3.6.4"},
    )

    assert result.returncode != 0
    assert "step 7a: candidate db image on the existing volume: version() or postgis_full_version() changed" in result.stderr
    assert not any(
        "/cand/" in line and " up " in f" {line} " and " app" in line
        for line in log_path.read_text().splitlines()
    )


@pytest.mark.parametrize(
    ("auth_fault", "message"),
    [
        (
            "candidate-unlinked-oidc",
            "configured but unlinked OIDC was incorrectly offered",
        ),
        (
            "accept-old-after-rotation",
            "original local password still signed in after rotation",
        ),
        (
            "linked-oidc-hidden",
            "stored OIDC identity was not offered as a candidate sign-in option",
        ),
        (
            "accept-rotated-after-rollback",
            "candidate-rotated password incorrectly worked after rollback",
        ),
        (
            "rollback-accounts-present",
            "candidate-only accounts relation survived rollback",
        ),
    ],
)
def test_mixed_auth_drill_fails_closed_on_transition_drift(
    tmp_path, auth_fault, message
):
    repo, base_ref, candidate_ref = _install_repo(tmp_path)

    result, log_path, _, scratch_root = _run(
        repo,
        ["--base", base_ref, "--candidate", candidate_ref],
        tmp_path,
        fail_up=False,
        auth_fault=auth_fault,
    )

    assert result.returncode != 0
    assert message in result.stderr
    combined_output = result.stdout + result.stderr + log_path.read_text()
    assert "original-password-contract" not in combined_output
    assert "rotated-password-contract" not in combined_output
    assert "b" * 64 not in combined_output
    assert list(scratch_root.glob("upgrade_check.*")) == []


def test_published_base_image_is_used_without_build_for_restore_and_rollback(tmp_path):
    repo, base_ref, candidate_ref = _install_repo(tmp_path, modern_auth=True)
    result, log_path, _, _ = _run(
        repo, ["--base", base_ref, "--candidate", candidate_ref,
               "--base-image", "registry.example.test/odograph@sha256:" + "a" * 64],
        tmp_path, fail_up=False, modern_auth=True,
    )
    assert result.returncode == 0, result.stderr
    base_up = [line for line in log_path.read_text().splitlines()
               if line.startswith("compose|") and "/base/" in line and " up " in line]
    assert base_up
    assert all("compose.base-image.override.yml" in line for line in base_up)
    assert all("--build" not in line for line in base_up)
    assert any("--no-build app" in line for line in base_up)


def test_drill_fails_when_compose_resolves_another_image_than_the_published_one(tmp_path):
    repo, base_ref, candidate_ref = _install_repo(tmp_path, modern_auth=True)
    result, log, _, _ = _run(
        repo, ["--base", base_ref, "--candidate", candidate_ref,
               "--base-image", "registry.example.test/odograph@sha256:" + "a" * 64],
        tmp_path, fail_up=False, modern_auth=True, extra_env={"FAKE_RESOLVED_IMAGE": "id of another image"},
    )
    assert result.returncode != 0
    assert "[FAIL] step 5: the app image the restore would use is not the published base release image" in result.stderr
    # Only the check of the archive ran, not the restore.
    assert len([line for line in log.read_text().splitlines() if line.startswith("child|restore|")]) == 1


def _app_files_program() -> str:
    [program] = re.findall(r"^APP_FILES_DIGEST='(.*?)'$", UPGRADE_SCRIPT.read_text(), re.M | re.S)
    return program


def test_app_image_digest_covers_every_file_a_restore_runs(tmp_path):
    root = UPGRADE_SCRIPT.parents[1]
    copied = {path for line in (root / "Dockerfile").read_text().replace("\\\n", " ").splitlines()
              if line.startswith("COPY ") for path in line.split()[1:-1]}
    # The trial's seed script is in the image, but no restore runs it.
    assert {"app/", "scripts/sql/account_bootstrap.sql", "scripts/dev_seed.py"} <= copied
    files = sorted(path for path in copied - {"scripts/dev_seed.py"} if not path.endswith("/"))
    for path in files:
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_bytes((root / path).read_bytes())
    for path in ("app/db.py", "app/application_roles.py", "migrations/001_init.sql", "static/app.css"):
        (tmp_path / path).parent.mkdir(exist_ok=True)
        (tmp_path / path).write_text((root / "app/application_roles.py").read_text())
        files.append(path)

    def digest() -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, "-c", _app_files_program()], cwd=tmp_path,
                              capture_output=True, text=True, timeout=20)

    whole = digest()
    assert whole.returncode == 0 and re.fullmatch(r"odograph-app-files [0-9a-f]{64}\n", whole.stdout), whole.stderr
    for path in files:
        content = (tmp_path / path).read_bytes()
        (tmp_path / path).write_bytes(content + b"# changed\n")
        assert digest().stdout != whole.stdout, path
        (tmp_path / path).write_bytes(content)
    (tmp_path / "scripts/sql/oidc_methods.sql").unlink()
    assert digest().returncode != 0


@pytest.mark.parametrize("frontend", ["docker", "podman"])
@pytest.mark.parametrize("published", [False, True])
def test_backup_restore_children_use_the_parent_compose_file_set(tmp_path, frontend, published):
    repo, base_ref, candidate_ref = _install_repo(tmp_path, candidate_db_image="db:native")
    args = ["--base", base_ref, "--candidate", candidate_ref, "--database-image-migration"]
    if published:
        args += ["--base-image", "registry.example.test/base:v1.0.0",
                 "--candidate-image", "registry.example.test/candidate:v2.0.0"]
    result, log, _, _ = _run(repo, args, tmp_path, frontend=frontend, fail_up=False)
    assert result.returncode == 0, result.stderr
    lines = log.read_text().splitlines()
    config = {line.split("|")[1]: re.findall(r"-f (\S+)", line)
              for line in lines if line.startswith("compose|") and line.endswith(" config")}
    children = [line.split("|") for line in lines if line.startswith("child|")]
    assert len(children) == 9
    assert {"/base/" in child[2] for child in children} == {False, True}
    for _, _, directory, files, command in children:
        assert files.split(":") == config[directory]
        assert command == ("docker compose" if frontend == "docker" else "podman-compose")


@pytest.mark.parametrize("frontend", ["docker", "podman"])
@pytest.mark.parametrize("inherited", [None, "unrelated"])
def test_drill_pins_the_project_name_for_compose_calls_and_children(tmp_path, frontend, inherited):
    repo, base_ref, candidate_ref = _install_repo(tmp_path, candidate_db_image="db:native")
    result, log, _, _ = _run(
        repo, ["--base", base_ref, "--candidate", candidate_ref, "--database-image-migration"],
        tmp_path, frontend=frontend, fail_up=False,
        extra_env={"COMPOSE_PROJECT_NAME": inherited} if inherited else None,
    )
    assert result.returncode == 0, result.stderr
    lines = log.read_text().splitlines()
    compose_names = [line.split("|")[2] for line in lines if line.startswith("project|compose|")]
    child_names = [line.split("|")[2] for line in lines if line.startswith("project|child|")]
    stamped = (tmp_path / "project-name").read_text().strip()

    # The very first compose call already sees the name, not just later ones.
    first = next(i for i, line in enumerate(lines) if line.startswith("compose|"))
    assert lines[first + 1] == f"project|compose|{stamped}"
    assert re.fullmatch(r"mtdrill\d+", stamped)
    assert compose_names and len(child_names) == 9
    assert set(compose_names) == set(child_names) == {stamped}
    assert "unrelated" not in log.read_text()


def test_drill_requires_each_restore_to_end_every_earlier_session(tmp_path):
    repo, base_ref, candidate_ref = _install_repo(tmp_path, modern_auth=True, owned_schema=True)
    result, log, _, _ = _run(
        repo, ["--base", base_ref, "--candidate", candidate_ref], tmp_path,
        fail_up=False, modern_auth=True, owned_schema=True,
    )

    assert result.returncode == 0, result.stderr
    assert (tmp_path / "version-reads").read_text() == "4\n"
    assert "step 6: the restore advanced every account version" in result.stdout
    assert "step 7: the session signed in before the upgrade still works" in result.stdout
    assert "step 8: the second restore gave every account another version" in result.stdout
    assert "step 9: every earlier sign-in is refused" in result.stdout
    # Only the last restore loads the base release's own archive, in the candidate.
    [restored] = [line for line in log.read_text().splitlines() if line.startswith("restored|")]
    assert "/cand/" in restored and restored.endswith("|made by the base release")


@pytest.mark.parametrize(
    ("fault", "message"),
    [
        ("page-error", "step 3: the session signed in before the backup does not work"),
        ("small-step", "step 5: the restore did not advance every account version"),
        ("lost-account", "step 5: the restore did not advance every account version"),
        ("session-survives", "step 6: a session from before the backup was not refused"),
        ("session-sent-elsewhere", "step 6: a session from before the backup was not refused"),
        ("session-ends-with-upgrade", "step 7: the session signed in before the upgrade does not work after it"),
        ("same-versions", "step 8: two restores of one archive gave an account the same version"),
        ("same-candidate-versions", "step 9: two restores of one archive gave an account the same version"),
    ],
)
def test_drill_fails_when_a_restore_leaves_an_earlier_session_usable(tmp_path, fault, message):
    repo, base_ref, candidate_ref = _install_repo(tmp_path, modern_auth=True, owned_schema=True)
    result, _, _, _ = _run(
        repo, ["--base", base_ref, "--candidate", candidate_ref], tmp_path,
        fail_up=False, modern_auth=True, owned_schema=True, auth_fault=fault,
    )

    assert result.returncode != 0
    assert f"[FAIL] {message}" in result.stderr


def _run_with_api_credentials(tmp_path, *, fault: str = "", schema: int = 48):
    repo, base_ref, candidate_ref = _install_repo(
        tmp_path, modern_auth=True, owned_schema=True, schema=schema)
    return _run(
        repo, ["--base", base_ref, "--candidate", candidate_ref], tmp_path,
        fail_up=False, modern_auth=True, owned_schema=True, auth_fault=fault,
        extra_env={"FAKE_SCHEMA_VERSION": str(schema)},
    )


def test_drill_requires_each_restore_to_end_every_earlier_api_credential(tmp_path):
    result, log, _, _ = _run_with_api_credentials(tmp_path)

    assert result.returncode == 0, result.stderr
    assert "step 6: the restore ended the API credentials from before the backup" in result.stdout
    assert "step 8: the second restore ended all earlier API credentials" in result.stdout
    requests = [line for line in log.read_text().splitlines() if "/api/v1/" in line]
    me, token, offer = [f"http|http://127.0.0.1:8077/api/v1/{path}" for path in ("me", "auth/token", "capabilities")]
    refused = [me, token]
    working = [token, me, me]  # refreshed, accepted, and its grant read
    assert requests == [
        offer, *working,  # before the backup
        *refused, *working,  # between the restores
        offer, token, me, *working,  # refreshed after the upgrade, and a new one
        *refused * 3, *working,  # after the rollback
        *refused * 4,  # after the restore into the candidate
    ]
    # A spent refresh token would be refused whatever the restore did.
    assert "reused-token" not in log.read_text()
    assert "issued-at-" not in result.stdout + result.stderr + log.read_text()


def test_drill_skips_api_credentials_for_a_base_without_them(tmp_path):
    result, log, _, _ = _run_with_api_credentials(tmp_path, schema=47)

    assert result.returncode == 0, result.stderr
    assert "API credentials" not in result.stdout
    assert "/api/v1/" not in log.read_text()


@pytest.mark.parametrize(
    ("fault", "message"),
    [
        ("api-issuance-failed", "step 3: could not issue API credentials before the backup"),
        ("api-access-error", "step 3: the API credentials issued before the backup do not work"),
        ("api-refresh-always-refused", "step 3: a live API refresh token was not accepted"),
        ("api-access-survives", "step 6: an API access token from before the backup was not refused"),
        ("api-refresh-survives", "step 6: an API refresh token from before the backup was not refused"),
        ("api-refresh-error", "step 6: an API refresh token from before the backup was not refused"),
        ("api-access-other-code", "step 6: an API access token from before the backup was not refused"),
        ("api-refresh-other-code", "step 6: an API refresh token from before the backup was not refused"),
        ("no-grant", "step 3: could not read the grant of the API credentials issued before the backup"),
        ("mobile-off-candidate", "step 7: the candidate does not offer mobile sign-in"),
        ("api-refresh-ends-with-upgrade", "step 7: the API credentials issued before the upgrade could not be refreshed"),
        ("new-grant", "step 7: the refreshed API credentials do not read the account under their grant"),
        ("api-access-survives-3", "step 8: the api-before-backup access token was not refused"),
        ("api-refresh-survives-3", "step 8: the api-before-backup refresh token was not refused"),
        ("api-refresh-survives-4", "step 9: the api-before-backup refresh token was not refused"),
    ],
)
def test_drill_fails_when_a_restore_leaves_an_api_credential_usable(tmp_path, fault, message):
    result, _, _, _ = _run_with_api_credentials(tmp_path, fault=fault)

    assert result.returncode != 0
    assert f"[FAIL] {message}" in result.stderr


def _run_database_image_migration(tmp_path, **options):
    repo, base_ref, candidate_ref = _install_repo(
        tmp_path, candidate_db_image="db:native", modern_auth=True, owned_schema=True, schema=48)
    return _run(
        repo, ["--base", base_ref, "--candidate", candidate_ref, "--database-image-migration"], tmp_path,
        fail_up=False, modern_auth=True, owned_schema=True,
        extra_env={"FAKE_SCHEMA_VERSION": "48", **options.pop("extra_env", {})}, **options)


def test_database_image_migration_ends_every_earlier_sign_in(tmp_path):
    result, _, _, _ = _run_database_image_migration(tmp_path)

    assert result.returncode == 0, result.stderr
    assert "step 7: the restore into the new database image ended every earlier sign-in" in result.stdout
    assert "still works" not in result.stdout


def test_database_image_migration_fails_when_a_sign_in_survives_it(tmp_path):
    result, _, _, _ = _run_database_image_migration(tmp_path, auth_fault="api-refresh-survives-3")

    assert result.returncode != 0
    assert ("[FAIL] step 7: the api-before-backup refresh token was not refused after the database image migration"
            in result.stderr)


# Both checkouts build one tag, so a build that did not happen leaves the other
# side's image there for the restore to run.
@pytest.mark.parametrize(("failed", "message"), [
    ("candidate", "step 7: the app image the restore would use is not the candidate's"),
    ("rollback", "step 8: the app image the restore would use is not the base release's"),
])
def test_drill_fails_when_a_restore_would_run_the_other_app_image(tmp_path, failed, message):
    result, log, _, _ = _run_database_image_migration(tmp_path, extra_env={"FAKE_FAILED_BUILD": failed})

    assert result.returncode != 0
    assert f"[FAIL] {message}" in result.stderr
    restores = [line for line in log.read_text().splitlines() if line.startswith("child|restore|")]
    # What ran: the checks of archives and the restores before this one.
    assert len(restores) == {"candidate": 3, "rollback": 4}[failed]


_PUBLISHED = {
    "source": [],
    "published": ["--base-image", "registry.example.test/odograph@sha256:" + "a" * 64,
                  "--candidate-image", "registry.example.test/odograph@sha256:" + "b" * 64],
}


@pytest.mark.parametrize("images", _PUBLISHED)
@pytest.mark.parametrize("frontend", ["docker", "podman"])
def test_every_switch_of_the_app_removes_the_old_container_and_checks_the_new_one(tmp_path, frontend, images):
    repo, base_ref, candidate_ref = _install_repo(tmp_path, modern_auth=True)
    result, log, _, _ = _run(
        repo, ["--base", base_ref, "--candidate", candidate_ref, *_PUBLISHED[images]], tmp_path,
        frontend=frontend, fail_up=False, modern_auth=True)

    assert result.returncode == 0, result.stderr
    for step, release in ((1, "base release"), (6, "base release"), (7, "candidate"),
                          (8, "base release"), (9, "candidate")):
        assert f"[PASS] step {step}: the running app uses the {release} image" in result.stdout
    lines = log.read_text().splitlines()
    # Everywhere else the whole project was taken down before.
    [removed] = [i for i, line in enumerate(lines) if line == f"runtime|{frontend}|rm app-container"]
    # Before the candidate's database, which its removal can let Compose replace.
    database, *_, app = [line for line in lines[removed:] if line.startswith("compose|") and " up " in line][:2]
    assert "/cand/" in database and database.endswith(" up -d db")
    assert "/cand/" in app and app.endswith("--no-deps app")
    assert not any("--force-recreate" in line for line in lines)


def test_drill_fails_when_the_candidate_app_start_replaces_the_database(tmp_path):
    repo, base_ref, candidate_ref = _install_repo(tmp_path, modern_auth=True)
    result, _, _, _ = _run(
        repo, ["--base", base_ref, "--candidate", candidate_ref], tmp_path,
        fail_up=False, modern_auth=True, extra_env={"FAKE_APP_FAULT": "database-replaced"})

    assert result.returncode != 0
    assert "[FAIL] step 7: starting the candidate app replaced the database container" in result.stderr


def test_drill_leaves_one_off_app_containers_alone(tmp_path):
    repo, base_ref, candidate_ref = _install_repo(tmp_path, modern_auth=True)
    result, log, _, _ = _run(
        repo, ["--base", base_ref, "--candidate", candidate_ref], tmp_path,
        fail_up=False, modern_auth=True, extra_env={"FAKE_APP_FAULT": "one-off"})

    assert result.returncode == 0, result.stderr
    assert "rm one-off-container" not in log.read_text()


@pytest.mark.parametrize("images", _PUBLISHED)
@pytest.mark.parametrize(("fault", "message"), [
    ("container-stays", "step 7: the running app uses image id of "),
    ("rm-refused", "could not remove the stopped app container"),
])
def test_drill_fails_when_the_base_app_would_run_as_the_candidate(tmp_path, images, fault, message):
    repo, base_ref, candidate_ref = _install_repo(tmp_path, modern_auth=True)
    result, _, _, _ = _run(
        repo, ["--base", base_ref, "--candidate", candidate_ref, *_PUBLISHED[images]], tmp_path,
        fail_up=False, modern_auth=True, extra_env={"FAKE_APP_FAULT": fault})

    assert result.returncode != 0
    assert f"[FAIL] {message}" in result.stderr


_BASE_WITH_GAP = " ".join(map(str, [*range(1, 53), 54]))


def _run_with_numbering_gap(tmp_path, *, published: bool = False, **ledgers: str):
    repo, base_ref, candidate_ref = _install_repo(
        tmp_path, modern_auth=True, owned_schema=True, schema=52,
        base_migrations=(54,), candidate_migrations=(100,))
    args = ["--base", base_ref, "--candidate", candidate_ref]
    if published:
        args += ["--candidate-image", "registry.example.test/odograph:v9.9.9"]
    result, _, _, _ = _run(
        repo, args, tmp_path, fail_up=False, modern_auth=True, owned_schema=True,
        extra_env={
            "FAKE_BASE_LEDGER": _BASE_WITH_GAP,
            "FAKE_CANDIDATE_LEDGER": f"{_BASE_WITH_GAP} 100",
            "FAKE_IMAGE_MIGRATIONS": f"odograph-known-migrations {_BASE_WITH_GAP} 100 end",
            **ledgers,
        },
    )
    return result


@pytest.mark.parametrize("published", [False, True], ids=["source", "published-image"])
def test_drill_accepts_migration_numbers_with_a_gap(tmp_path, published):
    result = _run_with_numbering_gap(tmp_path, published=published)

    assert result.returncode == 0, result.stderr
    assert "step 7a: candidate healthy, schema_version=100, every known migration applied" in result.stdout
    assert "all drill steps passed" in result.stdout


# Each wrong ledger keeps the expected length and newest number.
@pytest.mark.parametrize(("ledgers", "published", "message"), [
    ({"FAKE_CANDIDATE_LEDGER": f"{_BASE_WITH_GAP} 100".replace(" 52 ", " 53 ")}, False,
     "step 7: the applied migrations"),
    ({"FAKE_BASE_LEDGER": _BASE_WITH_GAP.replace(" 52 ", " 53 ")}, False,
     "step 8: the applied migrations"),
    ({"FAKE_CANDIDATE_LEDGER": ""}, False, "step 7: could not read the applied migrations"),
    ({"FAKE_IMAGE_MIGRATIONS": f"odograph-known-migrations {_BASE_WITH_GAP} 100"}, True,
     "step 7: could not read the migrations the candidate knows"),
    ({"FAKE_IMAGE_MIGRATIONS": "odograph-known-migrations end"}, True,
     "step 7: could not read the migrations the candidate knows"),
], ids=["candidate-ledger", "base-ledger", "unreadable-ledger", "cut-off-image-set", "empty-image-set"])
def test_drill_fails_on_a_ledger_that_is_not_the_expected_set(tmp_path, ledgers, published, message):
    result = _run_with_numbering_gap(tmp_path, published=published, **ledgers)

    assert result.returncode != 0
    assert f"[FAIL] {message}" in result.stderr


def test_drill_exports_the_project_name_right_after_defining_it():
    source = UPGRADE_SCRIPT.read_text()
    define = 'PROJECT="mtdrill${STAMP}"\n'
    assert source.count(define) == 1
    after = source.split(define, 1)[1]
    export = 'export COMPOSE_PROJECT_NAME="$PROJECT"\n'
    # Only comments may sit between the definition and the export.
    between = after.split(export, 1)[0].splitlines()
    assert all(line.startswith("#") for line in between)


def test_build_override_image_defaults_the_project_name():
    text = (REPO_ROOT / "compose.build.override.yml").read_text()
    image = yaml.safe_load(text)["services"]["app"]["image"]
    assert image == "${COMPOSE_PROJECT_NAME:-odograph}_app:dev"

    def render(env):
        return re.sub(
            r"\$\{(\w+):-([^}]*)\}", lambda match: env.get(match[1]) or match[2], image
        )

    valid_reference = re.compile(r"[a-z0-9]+(?:[._-][a-z0-9]+)*:[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}")
    assert render({}) == "odograph_app:dev"
    assert render({"COMPOSE_PROJECT_NAME": ""}) == "odograph_app:dev"
    assert render({"COMPOSE_PROJECT_NAME": "mtdrill123"}) == "mtdrill123_app:dev"
    for env in ({}, {"COMPOSE_PROJECT_NAME": "mtdrill123"}):
        assert valid_reference.fullmatch(render(env))


def _drill_workflow_run_script() -> str:
    workflow = yaml.load(
        (REPO_ROOT / ".github" / "workflows" / "upgrade-drill.yml").read_text(),
        Loader=yaml.BaseLoader,
    )
    steps = workflow["jobs"]["drill"]["steps"]
    return next(step for step in steps if step.get("name") == "Run upgrade and rollback drill")["run"]


def _drill_workflow_refs(tmp_path: Path, base_db: str, candidate_db: str):
    """A repo whose two commits carry the real compose.yaml with chosen db images.

    A value starting with "!" selects a malformed variant that keeps the db
    service itself: "!no-image" drops only its image line, "!null-image" leaves
    a comment where the value should be, and "!no-image-next-header-comment"
    drops the image and adds a comment to the following service's header so a
    line scanner would read that service's image.
    """
    real = (REPO_ROOT / "compose.yaml").read_text()
    match = re.search(r"^(  db:\n(?:(?!  \S).*\n)*?)    image: (\S+)\n", real, re.M)
    assert match, "compose.yaml must keep an image line in its db service"
    assert "\n  app:\n" in real

    def compose(db_image):
        if db_image == "!no-image":
            return real.replace(match[0], match[1])
        if db_image == "!null-image":
            return real.replace(match[0], match[1] + "    image: #disabled\n")
        if db_image == "!no-image-next-header-comment":
            return real.replace(match[0], match[1]).replace(
                "\n  app:\n", "\n  app: # application\n", 1
            )
        return real.replace(match[0], match[1] + f"    image: {db_image}\n")

    repo = tmp_path / "workflow-repo"
    (repo / "scripts").mkdir(parents=True)
    _write_executable(
        repo / "scripts" / "upgrade_check.sh",
        "#!/usr/bin/env bash\nprintf '%s\\n' \"$*\" > \"$ARGS_FILE\"\n"
        "printf 'compose_cmd=%s\\n' \"${COMPOSE_CMD-}\" >> \"$ARGS_FILE\"",
    )
    # Identities come from IDENTITY_<image>, with ":" and "." as "_"; an
    # image without one fails like an unreadable image.
    _write_executable(
        repo / "scripts" / "db_image_identity.sh",
        "#!/usr/bin/env bash\n"
        "printf '%s|%s\\n' \"$1\" \"${CONTAINER_RUNTIME-}\" >> \"$PROBE_LOG\"\n"
        "name=\"IDENTITY_${1//[:.]/_}\"\n"
        "[ -n \"${!name:-}\" ] || { echo \"error: $1: cannot probe\" >&2; exit 1; }\n"
        "printf '%s\\n' \"${!name}\"",
    )
    _git(repo, "init", "-q")
    _git(repo, "config", "user.name", "Upgrade Test")
    _git(repo, "config", "user.email", "upgrade@example.test")
    (repo / "compose.yaml").write_text(compose(base_db))
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "base")
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "compose.yaml").write_text(compose(candidate_db))
    _git(repo, "commit", "-qam", "candidate", "--allow-empty")
    return repo, base, _git(repo, "rev-parse", "HEAD")


def _run_drill_workflow_step(
    repo: Path, base: str, revision: str, tmp_path: Path, candidate_image="", identities=None,
):
    script = _write_executable(tmp_path / "drill-step.sh", "#!/usr/bin/env bash\n" + _drill_workflow_run_script())
    args_file = tmp_path / "drill-args"
    identity_env = {
        "IDENTITY_" + re.sub(r"[:.]", "_", image): identity
        for image, identity in (identities or {}).items()
    }
    result = subprocess.run(
        ["bash", str(script)], cwd=repo, capture_output=True, text=True, timeout=30,
        env={**os.environ, **identity_env, "BASE": base, "REVISION": revision,
             "CANDIDATE_IMAGE": candidate_image, "ARGS_FILE": str(args_file),
             "PROBE_LOG": str(tmp_path / "probe-log"),
             # The workflow's setup-python provides `python` with PyYAML; here
             # it is the interpreter running the suite.
             "PATH": f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}"},
    )
    return result, args_file


_SAME_IDENTITY = "postgresql=16.15 postgis=3.6.4 geos=3.11.1 proj=9.8.1 glibc=2.36 icu=72.1"
_NEW_IDENTITY = "postgresql=16.16 postgis=3.6.4 geos=3.11.1 proj=9.8.1 glibc=2.36 icu=72.1"


@pytest.mark.parametrize("candidate_image", ["", "registry.example.test/odograph@sha256:" + "a" * 64])
@pytest.mark.parametrize(
    ("base_db", "candidate_db", "candidate_identity", "mode"),
    [
        ("db:one", "db:one", None, ""),
        ("db:one", "db:two", _SAME_IDENTITY, " --database-image-swap"),
        ("db:one", "db:two", _NEW_IDENTITY, " --database-image-migration"),
    ],
)
def test_drill_workflow_selects_the_mode_from_db_images_and_identities(
    tmp_path, base_db, candidate_db, candidate_identity, mode, candidate_image
):
    repo, base, revision = _drill_workflow_refs(tmp_path, base_db, candidate_db)
    identities = {"db:one": _SAME_IDENTITY}
    if candidate_identity:
        identities[candidate_db] = candidate_identity
    result, args_file = _run_drill_workflow_step(
        repo, base, revision, tmp_path, candidate_image, identities
    )
    assert result.returncode == 0, result.stderr
    args, compose_cmd = args_file.read_text().splitlines()
    assert compose_cmd == "compose_cmd=docker compose"
    expected = f"--base {base} --candidate {revision}"
    if candidate_image:
        expected += f" --candidate-image {candidate_image}"
    assert args == expected + mode
    probes = (tmp_path / "probe-log").read_text().splitlines() if mode else []
    assert probes == ([f"{base_db}|docker", f"{candidate_db}|docker"] if mode else [])
    assert (tmp_path / "workflow-repo" / "evidence" / f"upgrade-drill-{base}.txt").exists()


@pytest.mark.parametrize("unreadable", ["db:one", "db:two"])
def test_drill_workflow_fails_closed_when_an_identity_cannot_be_read(tmp_path, unreadable):
    repo, base, revision = _drill_workflow_refs(tmp_path, "db:one", "db:two")
    identities = {"db:one": _SAME_IDENTITY, "db:two": _SAME_IDENTITY}
    del identities[unreadable]
    result, args_file = _run_drill_workflow_step(repo, base, revision, tmp_path, identities=identities)
    assert result.returncode != 0
    assert "cannot probe" in result.stderr
    assert not args_file.exists()


@pytest.mark.parametrize("malformed", ["!no-image", "!null-image", "!no-image-next-header-comment"])
@pytest.mark.parametrize("side", ["base", "candidate"])
def test_drill_workflow_fails_closed_when_a_ref_has_no_db_image(tmp_path, side, malformed):
    base_db, candidate_db = ("db:one", malformed) if side == "candidate" else (malformed, "db:one")
    repo, base, revision = _drill_workflow_refs(tmp_path, base_db, candidate_db)
    result, args_file = _run_drill_workflow_step(repo, base, revision, tmp_path)
    assert result.returncode != 0
    assert "could not read the db image" in result.stderr
    assert not args_file.exists()


@pytest.mark.parametrize("issuance_fails", [False, True])
def test_schema26_base_uses_the_seed_account_and_issued_device_logins(tmp_path, issuance_fails):
    repo, base_ref, candidate_ref = _install_repo(tmp_path, modern_auth=True, owned_schema=True)
    result, log, _, scratch = _run(
        repo, ["--base", base_ref, "--candidate", candidate_ref], tmp_path,
        fail_up=False, modern_auth=True, owned_schema=True,
        auth_fault="issuance-failed" if issuance_fails else "",
    )
    assert (result.returncode != 0) is issuance_fails, result.stderr
    assert (tmp_path / "signup-email").read_text() == "development@localhost.invalid"
    lines = log.read_text().splitlines()
    if issuance_fails:
        assert "could not issue synthetic tracking credentials" in result.stderr
        assert not any(line.startswith("child|") for line in lines)
        assert "tracking-issued-login" not in lines
    else:
        assert "tracking-issued-login" in lines
        # After each of the three restores and after the upgrade.
        assert lines.count("ingest-issued-login") == 4
        assert any("c.kind = 'device'" in line and "odograph_restore" in line for line in lines)
        assert "all drill steps passed" in result.stdout
    for secret in ("synthetic-track-secret", "synthetic-restore-secret"):
        assert secret not in result.stdout + result.stderr + log.read_text()
    assert list(scratch.glob("upgrade_check.*")) == []


@pytest.mark.parametrize("frontend", ["docker", "podman"])
@pytest.mark.parametrize("owned_schema", [False, True])
def test_detector_settles_after_a_restart_before_the_pre_backup_manifest(
    tmp_path, frontend, owned_schema
):
    repo, base_ref, candidate_ref = _install_repo(
        tmp_path, modern_auth=owned_schema, owned_schema=owned_schema
    )
    result, log, _, _ = _run(
        repo, ["--base", base_ref, "--candidate", candidate_ref], tmp_path,
        frontend=frontend, fail_up=False, modern_auth=owned_schema, owned_schema=owned_schema,
    )
    assert result.returncode == 0, result.stderr
    lines = log.read_text().splitlines()
    detected = next(i for i, line in enumerate(lines) if "source = 'detected'" in line)
    settled = [i for i, line in enumerate(lines) if "AS detector_settled" in line]
    assert len(settled) == 1
    base_app = [i for i, line in enumerate(lines)
                if line.startswith("compose|") and "/base/" in line
                and (line.endswith(" stop app") or line.endswith(" up -d app"))]
    stop, up = [i for i in base_app if detected < i < settled[0]]
    assert lines[stop].endswith(" stop app") and lines[up].endswith(" up -d app")
    first_backup = next(i for i, line in enumerate(lines) if line.startswith("child|backup|"))
    first_manifest = next(i for i, line in enumerate(lines) if "jsonb_strip_nulls(to_jsonb(t)" in line)
    assert settled[0] < first_manifest < first_backup
    per_device = "s.tracking_device_id = d.id" in lines[settled[0]]
    assert per_device is owned_schema
    assert ("WHERE s.id = 1" in lines[settled[0]]) is not owned_schema
    assert "[PASS] step 2d: detector restarted" in result.stdout
    for step in ("step 3", "step 8a"):
        assert f"[INFO] {step}: detector_state " in result.stdout
        assert f"[INFO] {step}: newest received_at " in result.stdout
    assert result.stdout.index("[INFO] step 3:") < result.stdout.index("[PASS] step 3:")
    assert result.stdout.index("[INFO] step 8a:") < result.stdout.index("[PASS] step 8a:")


@pytest.mark.parametrize("owned_schema", [False, True])
def test_detector_watermark_behind_a_point_fails_step_2d_before_backup(tmp_path, owned_schema):
    repo, base_ref, candidate_ref = _install_repo(
        tmp_path, modern_auth=owned_schema, owned_schema=owned_schema
    )
    result, log, _, _ = _run(
        repo, ["--base", base_ref, "--candidate", candidate_ref], tmp_path,
        fail_up=False, modern_auth=owned_schema, owned_schema=owned_schema,
        detector_unsettled=True,
    )
    assert result.returncode != 0
    assert "[FAIL] step 2d: detector watermark is behind a received point after restart" in result.stderr
    assert "[PASS] step 2d" not in result.stdout
    assert "step 3" not in result.stdout
    assert not any(line.startswith("child|") for line in log.read_text().splitlines())


@pytest.mark.parametrize("owned_schema", [False, True])
def test_step2_restart_waits_for_the_detector_overlap_margin(tmp_path, owned_schema):
    repo, base_ref, candidate_ref = _install_repo(
        tmp_path, modern_auth=owned_schema, owned_schema=owned_schema
    )
    result, log, _, _ = _run(
        repo, ["--base", base_ref, "--candidate", candidate_ref], tmp_path,
        fail_up=False, modern_auth=owned_schema, owned_schema=owned_schema,
    )
    assert result.returncode == 0, result.stderr
    lines = log.read_text().splitlines()
    detected = next(i for i, line in enumerate(lines) if "source = 'detected'" in line)
    margin = [i for i, line in enumerate(lines) if "AS overlap_margin_passed" in line]
    assert len(margin) == 1
    assert "now() - interval '65 seconds'" in lines[margin[0]]
    assert "/base/" in lines[margin[0]]
    settled = next(i for i, line in enumerate(lines) if "AS detector_settled" in line)
    stop = next(i for i, line in enumerate(lines)
                if i > detected and line.startswith("compose|") and "/base/" in line
                and line.endswith(" stop app"))
    assert detected < margin[0] < stop < settled


def test_step2_overlap_margin_timeout_fails_before_the_restart(tmp_path):
    repo, base_ref, candidate_ref = _install_repo(tmp_path)
    result, log, _, _ = _run(
        repo, ["--base", base_ref, "--candidate", candidate_ref], tmp_path,
        fail_up=False, extra_env={"FAKE_OVERLAP_PENDING": "1"},
    )
    assert result.returncode != 0
    assert (
        "[FAIL] step 2d: newest received point did not age past the 60 s detector overlap"
        " margin within 90 s"
    ) in result.stderr
    assert "[PASS] step 2c" in result.stdout
    lines = log.read_text().splitlines()
    margin = next(i for i, line in enumerate(lines) if "AS overlap_margin_passed" in line)
    assert not any(line.endswith(" stop app") for line in lines[margin:])
    assert "AS detector_settled" not in log.read_text()


def _rate_row(year=2026, rate="0.7250", h2="null", month="null", updated="2026-02-01") -> str:
    return (
        f'{{"year": {year}, "updated_at": "{updated}T00:00:00+00:00", "rate_per_mi": {rate},'
        f' "h2_start_month": {month}, "rate_h2_per_mi": {h2}}}'
    )


_RATE_2025 = _rate_row(2025, "0.7000")
_CORRECTED = _rate_row(h2="0.7600", month="7", updated="2026-12-30")


def _compare_rate_rows(
    tmp_path, base_rows, candidate_rows, *, comparison="assert_data_manifests_equal",
    base_schema=51, version=52,
):
    base, candidate = tmp_path / "base.txt", tmp_path / "candidate.txt"
    for path, schema, rows in ((base, base_schema, base_rows), (candidate, version, candidate_rows)):
        path.write_text("\n".join([
            "== schema_version ==", str(schema), "== exact_trips ==", _MANUAL_TRIP,
            "== exact_mileage_rates ==", *rows,
        ]) + "\n")
    originals = base.read_text(), candidate.read_text()
    script = _bash_with_functions(
        tmp_path, "rates.sh",
        (
            "step_pass", "step_fail", "assert_manifests_equal", "strip_schema_version_section",
            "assert_data_manifests_equal", "strip_reprocess_fields",
            "assert_reprocessed_data_manifests_equal", "apply_intended_differences",
        ),
        'SCRATCH="$1"\nBASE_SCHEMA_VERSION="$2"\n'
        'apply_intended_differences "$SCRATCH/base.txt" "$SCRATCH/candidate.txt" "$3"'
        ' "$SCRATCH/expected.txt" "$SCRATCH/upgraded.txt"\n'
        '"$4" "$SCRATCH/expected.txt" "$SCRATCH/upgraded.txt" rates',
    )
    result = subprocess.run(
        [str(script), str(tmp_path), str(base_schema), str(version), comparison],
        capture_output=True, text=True, timeout=20,
    )
    assert (base.read_text(), candidate.read_text()) == originals
    return result


_EDITED = _rate_row(h2="0.7500", month="9")


@pytest.mark.parametrize(
    "comparison", ["assert_data_manifests_equal", "assert_reprocessed_data_manifests_equal"])
@pytest.mark.parametrize("base_rows,candidate_rows,success", [
    ([_RATE_2025, _rate_row()], [_RATE_2025, _CORRECTED], True),
    ([_RATE_2025, _EDITED], [_RATE_2025, _EDITED], True),
    ([_RATE_2025, _rate_row()], [_RATE_2025, _rate_row()], False),
    ([_RATE_2025, _rate_row()], [_RATE_2025, _CORRECTED.replace("0.7600", "0.7500")], False),
    ([_RATE_2025, _rate_row()], [_RATE_2025, _CORRECTED.replace(": 7,", ": 8,")], False),
    ([_RATE_2025, _rate_row()], [_RATE_2025, _CORRECTED.replace(": 7,", ': "7",')], False),
    ([_RATE_2025, _rate_row()], [_RATE_2025, _CORRECTED.replace("0.7600", '"0.7600"')], False),
    ([_RATE_2025, _rate_row()], [_RATE_2025, _CORRECTED.replace("0.7600", "0.76")], False),
    ([_RATE_2025, _EDITED], [_RATE_2025, _CORRECTED], False),
    ([_RATE_2025, _EDITED], [_RATE_2025, _EDITED.replace("2026-02-01", "2026-12-30")], False),
    ([_RATE_2025, _rate_row()], [_RATE_2025.replace("2026-02-01", "2026-12-30"), _CORRECTED], False),
    ([_RATE_2025, _rate_row()], [_RATE_2025, _CORRECTED, _rate_row(2027)], False),
    ([_RATE_2025, _rate_row()], [_RATE_2025], False),
    ([_RATE_2025, _rate_row()], [_CORRECTED], False),
], ids=[
    "corrected", "edited-rate-kept", "not-corrected", "wrong-rate", "wrong-month", "text-month",
    "text-rate", "rate-scale", "edited-rate-changed", "edited-row-touched", "other-year-touched", "row-added", "row-lost", "other-year-lost",
])
def test_upgrade_across_052_expects_only_the_2026_rate_correction(
    tmp_path, comparison, base_rows, candidate_rows, success,
):
    result = _compare_rate_rows(tmp_path, base_rows, candidate_rows, comparison=comparison)
    assert (result.returncode == 0) is success, result.stdout + result.stderr


@pytest.mark.parametrize(
    "comparison", ["assert_data_manifests_equal", "assert_reprocessed_data_manifests_equal"])
@pytest.mark.parametrize("base_schema,version", [(51, 51), (52, 52), (52, 53)])
def test_an_upgrade_that_does_not_cross_052_allows_no_rate_change(
    tmp_path, comparison, base_schema, version,
):
    result = _compare_rate_rows(
        tmp_path, [_rate_row()], [_CORRECTED], comparison=comparison,
        base_schema=base_schema, version=version)
    assert result.returncode != 0
    assert "manifest mismatch (rates)" in result.stderr


@pytest.mark.parametrize("candidate_detector", [2, 3], ids=["same-detector", "reprocess"])
@pytest.mark.parametrize("candidate_row,success", [(_CORRECTED, True), (_rate_row(), False)])
def test_step_7a_applies_the_rate_correction_in_both_branches(
    tmp_path, candidate_detector, candidate_row, success,
):
    step = _extract_function(UPGRADE_SCRIPT.read_text(), "step7_upgrade")
    step_7a, later_steps, _ = step.partition("    verify_ownership_upgrade ")
    assert later_steps
    header = "== schema_version ==\n{}\n== exact_mileage_rates ==\n{}\n"
    (tmp_path / "manifest-after-ingest.txt").write_text(header.format(51, _rate_row()))
    (tmp_path / "candidate-rows.txt").write_text(header.format(52, candidate_row))
    script = _bash_with_functions(
        tmp_path, "step7a.sh",
        (
            "step_pass", "step_fail", "assert_manifests_equal", "strip_schema_version_section",
            "assert_data_manifests_equal", "strip_reprocess_fields",
            "assert_reprocessed_data_manifests_equal", "apply_intended_differences",
            "compare_with_upgraded", "step7_replay",
        ),
        'SCRATCH="$1"; BASE_SCHEMA_VERSION=51; BASE_DETECTOR_VERSION=2; CANDIDATE_DETECTOR_VERSION="$2"\n'
        'DATABASE_IMAGE_MODE=""; IMAGE_ONLY=0; CANDIDATE_IMAGE=""; CAND_DIR=candidate\n'
        "compose_base() { :; }; compose_cand() { :; }; wait_for_healthz() { :; }\n"
        "schema_version() { echo 52; }; candidate_versions() { echo 52; }; assert_ledger_is() { :; }\n"
        "verify_detector_reprocess() { :; }; verify_defaulted_additions() { :; }; wait_for_pg_ready() { :; }\n"
        "detector_lock_key_of() { echo 1; }; hold_detector_lock() { :; }; detector_lock_is_held() { :; }\n"
        "release_detector_lock() { :; }; replay_detector() { :; }; assert_seeded_edits() { :; }\n"
        "remove_stopped_app() { :; }; start_candidate_app() { :; }; assert_running_app_image() { :; }; step7_sign_ins() { :; }; assert_replay_covered() { :; }\n"
        'capture_manifest() { cp "$SCRATCH/candidate-rows.txt" "$2"; }\n'
        f"{step_7a}}}\nstep7_upgrade",
    )
    result = subprocess.run(
        [str(script), str(tmp_path), str(candidate_detector)],
        capture_output=True, text=True, timeout=20,
    )
    assert (result.returncode == 0) is success, result.stdout + result.stderr
    # The strict comparison, the one after the replay, and the reprocess's own.
    passes = {2: 2, 3: 3}[candidate_detector] if success else 0
    assert result.stdout.count("[PASS] step 7a") == passes


_DETECTED_TRIP_V2 = (
    '{"id": 1, "path": "0102", "source": "detected", "category": "business",'
    ' "distance_m": 1200.50, "updated_at": "2026-01-01T00:00:00+00:00", "detector_version": 2}'
)
_DETECTED_TRIP_V3 = (
    _DETECTED_TRIP_V2.replace('"detector_version": 2', '"detector_version": 3')
    .replace("2026-01-01T00:00:00", "2026-03-01T00:00:00")
)
_MANUAL_TRIP = (
    '{"id": 2, "source": "manual", "category": "personal", "distance_m": 5000,'
    ' "updated_at": "2026-01-02T00:00:00+00:00", "detector_version": 0}'
)
_STAYS = [
    '{"id": 10, "device": "test", "ended_at": "2026-01-01T01:00:00+00:00", "point_count": 5,'
    ' "started_at": "2026-01-01T00:30:00+00:00"}',
    '{"id": 11, "device": "test", "ended_at": "2026-01-01T03:00:00+00:00", "point_count": 7,'
    ' "started_at": "2026-01-01T02:00:00+00:00"}',
]


def _reprocessed_rows(**changes: tuple[str, str]) -> dict[str, str]:
    # Recreated stays get new ids, not necessarily in the original order.
    stays = [_STAYS[1].replace('"id": 11', '"id": 21'), _STAYS[0].replace('"id": 10', '"id": 20')]
    rows = {
        "base-trips": "\n".join([_DETECTED_TRIP_V2, _MANUAL_TRIP]),
        "cand-trips": "\n".join([_DETECTED_TRIP_V3, _MANUAL_TRIP]),
        "base-stays": "\n".join(_STAYS),
        "cand-stays": "\n".join(stays),
    }
    for key, (old, new) in changes.items():
        side = key.replace("_", "-")
        assert old in rows[side]
        rows[side] = rows[side].replace(old, new)
    return rows


def _run_detector_change(
    tmp_path: Path, rows: dict[str, str], *, candidate_version: int = 3,
    owned_schema: bool = False, rows_from: str = "start", extra_env: dict[str, str] | None = None,
):
    repo, base_ref, candidate_ref = _install_repo(
        tmp_path, modern_auth=owned_schema, owned_schema=owned_schema,
        candidate_detector_version=candidate_version,
    )
    rows_dir = tmp_path / "exact-rows"
    rows_dir.mkdir()
    for name, text in rows.items():
        (rows_dir / name).write_text(text + "\n")
    return _run(
        repo, ["--base", base_ref, "--candidate", candidate_ref], tmp_path,
        fail_up=False, modern_auth=owned_schema, owned_schema=owned_schema,
        extra_env={"FAKE_EXACT_ROWS_DIR": str(rows_dir), "FAKE_ROWS_FROM": rows_from, **(extra_env or {})},
    )


_REPROCESS_PASS = (
    "[PASS] step 7a: DETECTOR_VERSION 2 -> 3 reprocess finished on every eligible device"
    " and every detected trip carries version 3"
)
_REPROCESSED_DATA_DESC = (
    "data unchanged apart from the reprocess-owned fields"
    " (detected trip detector_version and updated_at, stay ids)"
)


@pytest.mark.parametrize("owned_schema", [False, True])
def test_detector_version_change_waits_for_the_reprocess_and_ignores_its_fields(
    tmp_path, owned_schema
):
    result, log, _, _ = _run_detector_change(
        tmp_path, _reprocessed_rows(), owned_schema=owned_schema, rows_from="replay"
    )
    assert result.returncode == 0, result.stderr
    assert _REPROCESS_PASS in result.stdout
    assert _REPROCESSED_DATA_DESC in result.stdout
    assert "all drill steps passed" in result.stdout
    lines = log.read_text().splitlines()
    waits = [i for i, line in enumerate(lines) if "AS detector_reprocessed" in line]
    assert len(waits) == 1
    assert "/cand/" in lines[waits[0]]
    if owned_schema:
        assert "a.is_enabled AND d.enabled AND d.revoked_at IS NULL" in lines[waits[0]]
        assert "s.detector_version <> 3" in lines[waits[0]]
        assert "received_at" not in lines[waits[0]]
    else:
        assert "s.detector_version = 3" in lines[waits[0]]
        assert "WHERE s.id = 1" in lines[waits[0]]
    stale = next(i for i, line in enumerate(lines)
                 if "source = 'detected' AND detector_version <> 3" in line)
    strict, replayed, reprocessed, restored = [i for i, line in enumerate(lines)
                                     if "/cand/" in line and "FROM trips t ORDER BY id" in line]
    assert strict < replayed < waits[0] < stale < reprocessed < restored
    assert result.stdout.index(_REPROCESS_PASS) < result.stdout.index(_REPROCESSED_DATA_DESC)


@pytest.mark.parametrize(
    "changes,shown",
    [
        ({"cand_trips": ('"distance_m": 1200.50', '"distance_m": 1200.51')}, '"distance_m"'),
        ({"cand_trips": ('"path": "0102"', '"path": "0103"')}, '"path"'),
        ({"cand_trips": ('"updated_at": "2026-01-02', '"updated_at": "2026-03-02')}, '"manual"'),
        ({"cand_trips": ('"detector_version": 0', '"detector_version": 3')}, '"manual"'),
        ({"cand_trips": ("\n" + _MANUAL_TRIP, "")}, '"manual"'),
        ({"cand_stays": ('"point_count": 7', '"point_count": 8')}, '"point_count"'),
        ({"cand_stays": ('"ended_at": "2026-01-01T01', '"ended_at": "2026-01-01T04')}, '"ended_at"'),
        ({"cand_trips": ('"distance_m": 5000', '"distance_m": "5000"')}, '"5000"'),
        ({"cand_trips": ('"distance_m": 1200.50', '"distance_m": "1200.50"')}, '"1200.50"'),
        ({"cand_trips": ('"distance_m": 1200.50', '"distance_m": 1200.5')}, "1200.5,"),
        ({"cand_stays": ('"point_count": 7', '"point_count": 7.0')}, "7.0"),
    ],
    ids=[
        "detected-distance", "detected-path", "manual-updated-at", "manual-detector-version",
        "deleted-trip", "stay-point-count", "stay-ended-at", "manual-number-to-string",
        "detected-number-to-string", "detected-number-scale", "stay-integer-to-decimal",
    ],
)
def test_detector_version_change_still_fails_on_real_data_changes(tmp_path, changes, shown):
    result, _, _, _ = _run_detector_change(tmp_path, _reprocessed_rows(**changes), rows_from="reprocess")
    assert result.returncode != 0
    assert _REPROCESS_PASS in result.stdout
    assert (
        "[FAIL] step 7a: candidate healthy, schema_version=1, every known migration applied, "
        + _REPROCESSED_DATA_DESC
    ) in result.stderr
    assert shown in result.stderr
    assert "step 7b" not in result.stdout


@pytest.mark.parametrize(
    "cand_trips,cand_stays",
    [
        ([_DETECTED_TRIP_V3, _MANUAL_TRIP], _STAYS),
        ([_DETECTED_TRIP_V2, _MANUAL_TRIP], [_STAYS[0].replace('"id": 10', '"id": 20'), _STAYS[1]]),
    ],
    ids=["detected-trip-version", "stay-id"],
)
def test_unchanged_detector_version_compares_reprocess_fields_exactly(
    tmp_path, cand_trips, cand_stays
):
    rows = {
        "base-trips": "\n".join([_DETECTED_TRIP_V2, _MANUAL_TRIP]),
        "cand-trips": "\n".join(cand_trips),
        "base-stays": "\n".join(_STAYS),
        "cand-stays": "\n".join(cand_stays),
    }
    result, log, _, _ = _run_detector_change(tmp_path, rows, candidate_version=2)
    assert result.returncode != 0
    assert (
        "[FAIL] step 7a: candidate healthy, schema_version=1, every known migration applied, data unchanged\n"
    ) in result.stderr
    assert "reprocess" not in result.stdout + result.stderr
    assert "AS detector_reprocessed" not in log.read_text()
    assert "detector_version <>" not in log.read_text()


def test_unchanged_detector_version_passes_identical_rows_without_a_reprocess_wait(tmp_path):
    rows = _reprocessed_rows()
    rows["cand-trips"], rows["cand-stays"] = rows["base-trips"], rows["base-stays"]
    result, log, _, _ = _run_detector_change(tmp_path, rows, candidate_version=2)
    assert result.returncode == 0, result.stderr
    assert (
        "[PASS] step 7a: candidate healthy, schema_version=1, every known migration applied, data unchanged\n"
    ) in result.stdout
    assert "DETECTOR_VERSION" not in result.stdout
    assert "AS detector_reprocessed" not in log.read_text()


def test_detector_reprocess_timeout_fails_step_7a_before_the_manifest(tmp_path):
    result, log, _, _ = _run_detector_change(
        tmp_path, _reprocessed_rows(), rows_from="reprocess", extra_env={"FAKE_REPROCESS_PENDING": "1"}
    )
    assert result.returncode != 0
    assert (
        "[FAIL] step 7a: DETECTOR_VERSION 2 -> 3 reprocess did not finish on every"
        " eligible device within 240 s"
    ) in result.stderr
    lines = log.read_text().splitlines()
    wait = next(i for i, line in enumerate(lines) if "AS detector_reprocessed" in line)
    assert not any("/cand/" in line and "FROM trips t ORDER BY id" in line for line in lines[wait:])


def test_stale_detected_trips_fail_step_7a_after_the_reprocess(tmp_path):
    result, _, _, _ = _run_detector_change(
        tmp_path, _reprocessed_rows(), rows_from="reprocess", extra_env={"FAKE_STALE_DETECTED_TRIPS": "2"}
    )
    assert result.returncode != 0
    assert (
        "[FAIL] step 7a: 2 detected trip(s) do not carry DETECTOR_VERSION 3 after the reprocess"
    ) in result.stderr
    assert _REPROCESS_PASS not in result.stdout


def test_drill_replays_the_detector_between_two_comparisons_with_background_passes_held_out(tmp_path):
    repo, base_ref, candidate_ref = _install_repo(tmp_path)
    result, log, _, _ = _run(
        repo, ["--base", base_ref, "--candidate", candidate_ref], tmp_path, fail_up=False)
    assert result.returncode == 0, result.stderr
    lines = [line for line in log.read_text().splitlines() if line.startswith("compose|") and "/cand/" in line]

    def first(text, after=0):
        return next(i for i in range(after, len(lines)) if text in lines[i])

    order = [first(" up -d db"), first("pg_advisory_lock("), first("AS detector_lock_holder")]
    order.append(first(" app", first(" up -d", order[-1])))
    for text in ("FROM trips t ORDER BY id", "AS detector_lock_holder", " stop app", "AS detector_lock_released",
                 " run --rm --no-deps -T app python - QA-IPHONE test", "FROM trips t ORDER BY id", " start app",
                 "reset-password"):
        order.append(first(text, order[-1] + 1))
    assert order == sorted(order)

    edits = [line for line in log.read_text().splitlines() if line.startswith(("http|http://127.0.0.1:8077/trips/", "edit|"))]
    routes = [line.rsplit("8077", 1)[1] for line in edits if line.startswith("http|")]
    assert routes == ["/trips/1/split", "/trips/merge_selected", "/trips/2/notes", "/trips/12/exclusion",
                      "/trips/13/exclusion", "/trips/6/expenses"]
    assert "distance_snapped_m = 1050.0" in log.read_text()


@pytest.mark.parametrize("fault,message", [
    ({"FAKE_LOCK_FAULT": "refused"}, "step 7: could not hold the detector lock before the candidate starts"),
    ({"FAKE_LOCK_FAULT": "lost"}, "step 7: the detector lock was lost before the first comparison"),
    ({"FAKE_REPLAY_EXIT": "1"}, "step 7: the full reprocess did not cover every seeded device"),
    ({"FAKE_LOST_EDIT": "notes"}, "step 7a: a full reprocess of every device changed nothing but its own fields"),
    ({"FAKE_LOST_EDIT": "suppress"}, "step 7a: a full reprocess of every device changed nothing but its own fields"),
    ({"FAKE_RECORD_EXIT": "2"}, "could not capture the trip record for manifest-before.txt"),
    ({"FAKE_AUTH_FAULT": "edit-refused"}, "step 2: could not add the merge, split, notes"),
], ids=["lock-refused", "lock-lost", "replay-failed", "lost-notes", "lost-merge", "no-record", "edit-refused"])
def test_drill_fails_when_an_edit_is_lost_or_cannot_be_checked(tmp_path, fault, message):
    repo, base_ref, candidate_ref = _install_repo(tmp_path)
    result, _, _, _ = _run(
        repo, ["--base", base_ref, "--candidate", candidate_ref], tmp_path, fail_up=False, extra_env=fault)
    assert result.returncode != 0
    assert f"[FAIL] {message}" in result.stderr
    # Whatever failed, the session that holds the lock is gone.
    assert not (tmp_path / "lock-holder").exists()


@pytest.mark.parametrize("replayed,shown", [
    (_ALL_REPLAYED.rsplit("\n", 1)[0], "account 1, device 3: 1 points before the upgrade, replayed none"),
    (_ALL_REPLAYED.replace("2 37", "2 36"), "account 1, device 2: 37 points before the upgrade, replayed 36"),
], ids=["missing-device", "missing-point"])
def test_drill_fails_when_the_replay_leaves_out_a_device_or_point(tmp_path, replayed, shown):
    repo, base_ref, candidate_ref = _install_repo(tmp_path, modern_auth=True, owned_schema=True)
    result, _, _, _ = _run(
        repo, ["--base", base_ref, "--candidate", candidate_ref], tmp_path, fail_up=False,
        modern_auth=True, owned_schema=True, extra_env={"FAKE_REPLAYED": replayed})
    assert result.returncode != 0
    assert shown in result.stderr
    assert "[FAIL] step 7: the full reprocess did not cover every device and point" in result.stderr


@pytest.mark.parametrize("fault,message", [
    ("stalled-probe", "step 7: could not hold the detector lock before the candidate starts"),
    ("stalled-release", "step 7: the drill's detector lock session did not end"),
])
def test_a_stalled_lock_call_is_cut_off_and_cleanup_still_finishes(tmp_path, fault, message):
    repo, base_ref, candidate_ref = _install_repo(tmp_path)
    script = repo / "scripts" / "upgrade_check.sh"
    source = script.read_text()
    for name, usual, short in (("WAIT", 90, 3), ("RELEASE", 20, 3), ("PROBE", 15, 2)):
        assert f"\nDETECTOR_LOCK_{name}_S={usual}\n" in source
        source = source.replace(f"DETECTOR_LOCK_{name}_S={usual}", f"DETECTOR_LOCK_{name}_S={short}")
    script.write_text(source)
    # The stalled call would last a minute, longer than _run waits.
    result, log, _, scratch = _run(
        repo, ["--base", base_ref, "--candidate", candidate_ref], tmp_path, fail_up=False,
        extra_env={"FAKE_LOCK_FAULT": fault})
    assert result.returncode != 0
    assert f"[FAIL] {message}" in result.stderr
    assert log.read_text().splitlines()[-1].startswith("runtime|podman|image ls")
    assert list(scratch.glob("upgrade_check.*")) == []
    with pytest.raises(ProcessLookupError):
        os.kill(int((tmp_path / "lock-holder").read_text()), 0)


def _run_groups(tmp_path: Path, body: str) -> subprocess.CompletedProcess:
    script = _bash_with_functions(
        tmp_path, "groups.sh", ("supervise", "start_group", "group_command_runs", "end_group", "bounded"),
        f'SCRATCH="$1"\n{body}')
    return subprocess.run([str(script), str(tmp_path)], capture_output=True, text=True, timeout=20)


def _assert_gone(pid: int) -> None:
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.05)
    pytest.fail(f"process {pid} is still there")


@pytest.mark.parametrize("child", ["sleep 30", "trap '' TERM; sleep 30"], ids=["plain", "ignores-term"])
def test_a_bound_holds_when_the_command_leaves_a_child_on_its_output(tmp_path, child):
    started = time.monotonic()
    result = _run_groups(tmp_path, f'''
leaves_a_child() {{ ({child}) & echo "$!" > "$SCRATCH/child"; echo answer; return "$1"; }}
for status in 0 7; do
    code=0
    answer="$(bounded 5 leaves_a_child "$status")" || code=$?
    echo "$answer $code"
done''')
    # Well before the bound: the command's own end is what counts.
    assert time.monotonic() - started < 5
    assert (result.returncode, result.stdout, result.stderr) == (0, "answer 0\nanswer 7\n", "")
    _assert_gone(int((tmp_path / "child").read_text()))


def test_a_bound_ends_the_whole_group_of_a_command_that_runs_on(tmp_path):
    started = time.monotonic()
    result = _run_groups(tmp_path, '''
runs_on() { (trap '' TERM; sleep 30) & echo "$!" > "$SCRATCH/child"; echo partial; sleep 30; }
if answer="$(bounded 1 runs_on)"; then exit 9; fi
echo ended''')
    assert time.monotonic() - started < 8
    assert (result.returncode, result.stdout, result.stderr) == (0, "ended\n", "")
    _assert_gone(int((tmp_path / "child").read_text()))


def test_a_group_id_stays_the_drills_after_its_command_ended(tmp_path):
    result = _run_groups(tmp_path, '''
start_group "$SCRATCH/status" true
while group_command_runs "$GROUP_PID" "$SCRATCH/status"; do sleep 0.05; done
kill -0 -- "-$GROUP_PID" && echo reserved
end_group "$GROUP_PID" "$SCRATCH/status"
for _ in {1..100}; do kill -0 -- "-$GROUP_PID" 2>/dev/null || break; sleep 0.05; done
kill -0 -- "-$GROUP_PID" 2>/dev/null || echo released
# Without its leader, a saved id may name a group the drill never started.
kill() { [ "$1" = -0 ] || echo "signalled $*"; [ "$1" != -0 ]; }
end_group "$GROUP_PID" "$SCRATCH/status"''')
    assert (result.returncode, result.stdout, result.stderr) == (0, "reserved\nreleased\n", "")


@pytest.mark.parametrize("before", ["", 'kill -TERM -- "-$GROUP_PID"; sleep 0.2'], ids=["running", "being-ended"])
def test_a_running_command_ends_when_the_drill_is_killed(tmp_path, before):
    result = _run_groups(tmp_path, f'''
runs_on() {{ trap '' TERM; echo "$BASHPID" > "$SCRATCH/child"; sleep 30; }}
start_group "$SCRATCH/status" runs_on
until [ -s "$SCRATCH/child" ]; do sleep 0.05; done
{before}
kill -KILL "$$"''')
    assert result.returncode == -signal.SIGKILL
    _assert_gone(int((tmp_path / "child").read_text()))


def test_a_bound_that_cannot_open_its_output_ends_no_other_group(tmp_path):
    result = _run_groups(tmp_path, '''
start_group "$SCRATCH/status" sleep 30
other="$GROUP_PID"
mktemp() { mkdir "$SCRATCH/bounded.out"; : > "$SCRATCH/bounded"; echo "$SCRATCH/bounded"; }
bounded 1 true 2>/dev/null || echo failed
kill -0 "$other" && echo kept
end_group "$other" "$SCRATCH/status"''')
    assert (result.returncode, result.stdout, result.stderr) == (0, "failed\nkept\n", "")


def test_manifest_comparison_ends_lines_at_newlines_only(tmp_path):
    # PostgreSQL leaves these two separators unescaped in JSON, and Python's
    # splitlines() would break a row at them.
    script = _bash_with_functions(
        tmp_path, "separators.sh",
        ("step_pass", "step_fail", "assert_manifests_equal", "strip_schema_version_section",
         "assert_data_manifests_equal", "strip_reprocess_fields", "assert_reprocessed_data_manifests_equal",
         "apply_intended_differences", "compare_with_upgraded"),
        'SCRATCH="$1"; BASE_SCHEMA_VERSION=51\ncompare_with_upgraded candidate "$2" 52 "step 7a: same"')

    def manifest(notes: str) -> str:
        row = json.dumps({"id": 1, "notes": notes, "source": "manual"}, ensure_ascii=False)
        return f"== schema_version ==\n52\n== exact_trips ==\n{row}\n== exact_mileage_rates ==\n{_rate_row()}\n"

    for comparison in ("assert_data_manifests_equal", "assert_reprocessed_data_manifests_equal"):
        for before, after, same in (
            ("a\u2028b\u2029c", "a\u2028b\u2029c", True), ("a\u2028b", "a\u2029b", False),
        ):
            (tmp_path / "manifest-after-ingest.txt").write_text(manifest(before), encoding="utf-8")
            (tmp_path / "candidate.txt").write_text(
                manifest(after).replace(_rate_row(), _CORRECTED), encoding="utf-8")
            result = subprocess.run(
                [str(script), str(tmp_path), comparison], capture_output=True, text=True, timeout=20)
            assert (result.returncode == 0) is same, result.stdout + result.stderr
            assert "Traceback" not in result.stderr
            # Rewriting the rate rows leaves every other line as it was.
            assert manifest(after).split("\n")[3] in (tmp_path / "candidate-found.txt").read_text(
                encoding="utf-8").split("\n")


def test_a_difference_is_allowed_only_while_it_is_listed(tmp_path):
    header = "== exact_reference_mileage_rates ==\n{}\n"
    base_row = '{"year": 2026, "rate_per_mi": 0.7250, "h2_start_month": null, "rate_h2_per_mi": null}'
    (tmp_path / "manifest-after-ingest.txt").write_text(header.format(base_row))
    (tmp_path / "after.txt").write_text(header.format(
        '{"year": 2026, "rate_per_mi": 0.7250, "h2_start_month": 7, "rate_h2_per_mi": 0.7600}'))
    script = _bash_with_functions(
        tmp_path, "listed.sh",
        ("step_pass", "step_fail", "assert_manifests_equal", "strip_schema_version_section",
         "assert_data_manifests_equal", "apply_intended_differences", "compare_with_upgraded"),
        'SCRATCH="$1"; BASE_SCHEMA_VERSION=51\n'
        'compare_with_upgraded after assert_data_manifests_equal 52 rates')
    listed = script.read_text()
    entry = '    "mileage rates|reference_mileage_rates.rate_h2_per_mi|july-2026-rate|52|0.7600"\n'
    assert entry in listed
    outcomes = {}
    for name, text in (("listed", listed), ("unlisted", listed.replace(entry, "")),
                       ("unknown-rule", listed.replace(entry, entry.replace("july-2026-rate", "anything")))):
        script.write_text(text)
        outcomes[name] = subprocess.run([str(script), str(tmp_path)], capture_output=True, text=True, timeout=20)
    assert outcomes["listed"].returncode == 0, outcomes["listed"].stderr
    assert outcomes["unlisted"].returncode != 0
    assert "manifest mismatch (rates)" in outcomes["unlisted"].stderr
    assert "unknown rule in the intended differences" in outcomes["unknown-rule"].stderr


@pytest.mark.parametrize("side", ["base", "candidate"])
def test_unreadable_detector_version_fails_before_anything_starts(tmp_path, side):
    repo, base_ref, candidate_ref = _install_repo(tmp_path)
    if side == "base":
        _git(repo, "checkout", "-q", base_ref)
    (repo / "app" / "detector" / "runner.py").write_text("DETECTOR_VERSION = BASE + 1\n")
    _git(repo, "commit", "-qam", "unreadable detector version")
    ref = _git(repo, "rev-parse", "HEAD")
    if side == "base":
        args = ["--base", ref, "--candidate", candidate_ref]
    else:
        args = ["--base", base_ref, "--candidate", ref]
    result, log, _, _ = _run(repo, args, tmp_path, fail_up=False)
    assert result.returncode != 0
    assert (
        f"[FAIL] materialize: could not read DETECTOR_VERSION from the {side}"
        " app/detector/runner.py"
    ) in result.stderr
    assert not any(line.startswith("compose|") and " up " in line
                   for line in log.read_text().splitlines())


@pytest.mark.parametrize("count,enabled", [(1, True), (2, True), (1, False), (0, True)])
def test_tracking_issuance_refuses_any_other_account_state(monkeypatch, capsys, count, enabled):
    from app import account_context, accounts, application_roles, capacity, tracking

    program = _extract_function(UPGRADE_SCRIPT.read_text(), "issue_synthetic_tracking_credentials")
    program = program.split("<<'PYEOF'\n", 1)[1].split("\nPYEOF", 1)[0]
    control, runtime, scoped = object(), object(), object()
    created = []
    owners = []

    class Connection:
        async def execute(self, statement):
            assert statement == "SELECT count(*) FROM accounts"
            return self

        async def fetchone(self):
            return (count,)

    @asynccontextmanager
    async def pools(url):
        assert url == "synthetic-database-url"
        yield SimpleNamespace(control=control, runtime=runtime)

    @asynccontextmanager
    async def control_connection(pool):
        assert pool is control
        yield Connection()

    async def lookup(conn, email):
        assert email == "development@localhost.invalid"
        return {"id": 41, "is_enabled": enabled, "auth_version": 3} if count else None

    @asynccontextmanager
    async def connection():
        yield scoped

    def account_pool(pool, principal):
        assert pool is runtime
        assert principal == account_context.AccountPrincipal(41, True, 3)
        return SimpleNamespace(connection=connection)

    async def create_device(conn, label):
        assert conn is scoped
        # The real contract: blocking serving work needs an operation owner.
        owner = capacity.current_owner()
        assert owner is not None
        assert owner.lane == "background"
        assert owner.principal == account_context.AccountPrincipal(41, True, 3)
        assert await capacity.owned_thread(lambda: label) == label
        owners.append(owner)
        created.append(label)
        return SimpleNamespace(username="odograph_" + label, secret="synthetic-secret")

    monkeypatch.setenv("DATABASE_URL", "synthetic-database-url")
    monkeypatch.setattr(application_roles, "application_role_pools", pools)
    monkeypatch.setattr(account_context, "control_connection", control_connection)
    monkeypatch.setattr(account_context, "AccountPool", account_pool)
    monkeypatch.setattr(accounts, "get_account_by_email", lookup)
    monkeypatch.setattr(tracking, "create_device", create_device)
    if count == 1 and enabled:
        exec(compile(program, "drill-tracking-issuance", "exec"), {})
        assert created == ["test", "postrestore-check"]
        assert len(owners) == 2 and owners[0] is owners[1]
        assert capacity.current_owner() is None
        assert "odograph_test" in capsys.readouterr().out
    else:
        with pytest.raises(RuntimeError, match="sole synthetic development account"):
            exec(compile(program, "drill-tracking-issuance", "exec"), {})
        assert created == []
        assert capsys.readouterr().out == ""


def test_occupied_port_probe_keeps_failure_diagnostics_visible(tmp_path):
    helper = _extract_function(UPGRADE_SCRIPT.read_text(), "port_in_use")
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        script = _write_executable(
            tmp_path / "probe.sh",
            f"#!/usr/bin/env bash\nHEALTH_PORT={listener.getsockname()[1]}\n{helper}\n"
            'if port_in_use; then echo "port is occupied" >&2; exit 9; fi\nexit 0',
        )
        result = subprocess.run([str(script)], capture_output=True, text=True, timeout=10)
    assert result.returncode == 9
    assert result.stderr == "port is occupied\n"


@pytest.mark.parametrize("frontend", ["docker compose", "podman-compose"])
def test_image_cleanup_removes_exact_task_tags_only(tmp_path, frontend):
    source = UPGRADE_SCRIPT.read_text()
    functions = "\n".join(_extract_function(source, name)
                          for name in ("runtime_cmd", "remove_stamp_images"))
    project = "mtdrill12345"
    own_images = [f"localhost/{project}_app:dev", f"{project}-app:latest",
                  f"{project}_app:dev", f"localhost/{project}-app:old"]
    images = tmp_path / "images"
    images.write_text("\n".join(own_images + [
        own_images[0], f"localhost/{project}_app:<none>",
        f"localhost/{project}6_app:dev", f"{project}-app-other:dev",
        "ghcr.io/example/odograph:v1", "<none>:<none>",
    ]) + "\n")
    log = tmp_path / "runtime.log"
    binary = "docker" if frontend == "docker compose" else "podman"
    _write_executable(
        tmp_path / binary,
        "#!/usr/bin/env bash\nset -eu\n"
        'printf "%s\\n" "$*" >> "$RUNTIME_LOG"\n'
        'case "$1" in\n'
        '  image) [ "$*" = "image ls --format {{.Repository}}:{{.Tag}}" ]; cat "$IMAGES" ;;\n'
        '  rmi) [ "$#" = 2 ] ;;\n'
        '  *) exit 99 ;;\nesac',
    )
    script = _write_executable(
        tmp_path / "cleanup.sh",
        f"#!/usr/bin/env bash\nset -euo pipefail\nPROJECT={project}\n"
        f"compose_cmd='{frontend}'\n{functions}\nremove_stamp_images",
    )
    result = subprocess.run(
        [str(script)], capture_output=True, text=True, timeout=10,
        env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}",
             "RUNTIME_LOG": str(log), "IMAGES": str(images)},
    )
    assert result.returncode == 0, result.stderr
    removed = [line.removeprefix("rmi ") for line in log.read_text().splitlines()
               if line.startswith("rmi ")]
    assert removed == sorted(own_images)
