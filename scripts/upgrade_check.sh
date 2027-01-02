#!/usr/bin/env bash
# Maintainer-facing, disposable Compose drill that rehearses backup, restore,
# application upgrade, and rollback from a source ref to either another
# source ref or a published candidate image. Safe by construction: every
# container, volume, and built image it creates is scoped to one unique-per-run
# project (a "mtdrill<epoch>"
# directory basename, which Compose turns into its project name), and the
# script only ever removes a volume whose name begins with that exact stamp.
# It never runs a compose command from this repository's own working tree.
#
# Usage:
#   scripts/upgrade_check.sh --base REF --candidate REF [--keep]
#   scripts/upgrade_check.sh --base REF --candidate REF --candidate-image IMAGE [--keep]
#   scripts/upgrade_check.sh --base REF --candidate REF --database-image-migration [--keep]
#   scripts/upgrade_check.sh --base REF --candidate REF --database-image-swap [--keep]
#   scripts/upgrade_check.sh --base REF --candidate REF [--candidate-image IMAGE] --image-only [--keep]
#
# --image-only rehearses the v1 promise: the candidate stage keeps the base
# install's compose.yaml and .env unchanged and swaps only the app image.
#
# REF is any git commit-ish resolvable in this checkout (tag, branch, SHA).
# --keep skips container/volume/scratch teardown at exit, for inspecting a
# run (successful or failed) in place.
#
# Env vars:
#   COMPOSE_CMD   override compose command autodetection, e.g. "podman-compose"
#                 (the frontend only: no -p option; the project name is set by this script)
set -euo pipefail

HEALTH_PORT=8077
BASE_URL="http://127.0.0.1:${HEALTH_PORT}"
ADMIN_EMAIL="development@localhost.invalid"
POSTRESTORE_DEVICE="postrestore-check"
BASE_SCHEMA_VERSION=0
INGEST_USERNAME="owntracks"
OIDC_ISSUER="https://idp.example.test"
OIDC_CLIENT_ID="upgrade-drill-client"
OIDC_SUBJECT="upgrade-drill-subject"
OIDC_EMAIL="drill-oidc@example.test"
# The devices dev_seed.py and send_test_track.sh record points for.
SEEDED_DEVICES=(QA-IPHONE test)
DETECTOR_LOCK_NAME="odograph-upgrade-drill"
DETECTOR_LOCK_CLIENT=""
DETECTOR_LOCK_RESULT=""
DETECTOR_LOCK_BACKEND=""
# Seconds to get the lock, to end its session, and for one question about it.
DETECTOR_LOCK_WAIT_S=90
DETECTOR_LOCK_RELEASE_S=20
DETECTOR_LOCK_PROBE_S=15

# Every difference an upgrade may make to the recorded data, one per line:
# "area|table.field|rule|since|value". An entry applies when the base predates
# migration `since` and the candidate has it. Any other difference fails.
#
#   new-default      a NOT NULL column added with a default. The exact rows drop
#                    nulls, so a nullable column compares equal without an
#                    entry. The column is left out of both sides, and every
#                    candidate row must then hold `value`.
#   july-2026-rate   a flat 0.7250 rate for 2026 gains `value` from July on.
#
# A new rule is a function in apply_intended_differences that rewrites the
# expected rows. The new-default entries cover migrations after the schema
# below, which every drill base already has; tests/test_upgrade_check_script.py
# fails when a later migration adds such a column without an entry.
# shellcheck disable=SC2034 # read by the migration scan test
EXACT_ROW_ADDITIONS_AFTER_SCHEMA=25
INTENDED_DIFFERENCES=(
    "address lookup|trips.geocode_generation|new-default|41|1"
    "road snapping|trips.snap_capacity_needed_bytes|new-default|42|0"
    "mileage rates|mileage_rates.rate_h2_per_mi|july-2026-rate|52|0.7600"
    "mileage rates|reference_mileage_rates.rate_h2_per_mi|july-2026-rate|52|0.7600"
)

usage() {
    cat >&2 <<'EOF'
usage: scripts/upgrade_check.sh --base REF --candidate REF [--base-image IMAGE] [--candidate-image IMAGE] [--database-image-migration | --database-image-swap | --image-only] [--keep]

Runs a disposable Compose backup/restore/upgrade/rollback rehearsal from a
base git ref to a candidate git ref. When --candidate-image is given, the
candidate tree supplies Compose and operational scripts while its app service
uses that exact published image. Never touches the default Compose project,
any existing container/volume, or the repository working tree.

  --base REF              git commit-ish for the currently-supported release
  --base-image IMAGE      exact earlier app image, instead of rebuilding base source
  --candidate REF         git commit-ish to build as the candidate
  --candidate-image IMAGE published candidate image, an exact release
                          tag (vX.Y.Z) or full digest; omitted to build
                          candidate source
  --database-image-migration
                          allow exactly the rendered db image change and exercise
                          fresh-volume candidate restore plus old-image rollback
  --database-image-swap   allow exactly the rendered db image change when both
                          images report the same database identity
                          (scripts/db_image_identity.sh), and exercise the
                          candidate image and then the base image again on the
                          same volume
  --image-only            keep the base compose.yaml and .env for the candidate
                          stage and change only the app image to the candidate
                          image (built from --candidate, or --candidate-image);
                          the db service stays the base's
  --keep                  skip container/volume/scratch cleanup for debugging

Base and candidate trees may differ in their app service, but the rendered db
service must be identical by default. Migration and swap modes allow only the
rendered db image to change; any other db-service drift needs a
release-specific drill. Image-only mode never changes the db service.
EOF
    exit "${1:-1}"
}

BASE_REF=""
BASE_IMAGE=""
CANDIDATE_REF=""
CANDIDATE_IMAGE=""
# Empty for the standard drill, else "migration" or "swap".
DATABASE_IMAGE_MODE=""
IMAGE_ONLY=0
KEEP=0
while [ "$#" -gt 0 ]; do
    case "$1" in
        --base)
            [ "$#" -ge 2 ] || { echo "error: --base requires a value" >&2; usage; }
            BASE_REF="$2"; shift 2 ;;
        --base-image)
            [ "$#" -ge 2 ] || { echo "error: --base-image requires a value" >&2; usage; }
            BASE_IMAGE="$2"; shift 2 ;;
        --candidate)
            [ "$#" -ge 2 ] || { echo "error: --candidate requires a value" >&2; usage; }
            CANDIDATE_REF="$2"; shift 2 ;;
        --candidate-image)
            [ "$#" -ge 2 ] || { echo "error: --candidate-image requires a value" >&2; usage; }
            CANDIDATE_IMAGE="$2"; shift 2 ;;
        --database-image-migration|--database-image-swap)
            requested_mode="${1#--database-image-}"
            if [ -n "$DATABASE_IMAGE_MODE" ] && [ "$DATABASE_IMAGE_MODE" != "$requested_mode" ]; then
                echo "error: --database-image-migration and --database-image-swap are mutually exclusive" >&2
                usage
            fi
            DATABASE_IMAGE_MODE="$requested_mode"; shift ;;
        --image-only) IMAGE_ONLY=1; shift ;;
        --keep) KEEP=1; shift ;;
        -h|--help) usage 0 ;;
        *) echo "error: unrecognized argument: $1" >&2; usage ;;
    esac
done
if [ -z "$BASE_REF" ] || [ -z "$CANDIDATE_REF" ]; then
    echo "error: --base and --candidate are both required" >&2
    usage
fi
if [ "$IMAGE_ONLY" -eq 1 ] && [ -n "$DATABASE_IMAGE_MODE" ]; then
    echo "error: --image-only and --database-image-${DATABASE_IMAGE_MODE} are mutually exclusive" >&2
    usage
fi

immutable_image_ref() {
    local ref="$1"
    # Only a full digest or an exact release tag (vX.Y.Z, optionally with a
    # prerelease suffix) pins one build. Floating aliases such as v1, v0.11
    # and latest are refused.
    local digest_re='^[^[:space:]@]+@sha256:[[:xdigit:]]{64}$'
    local tag_re='^[^[:space:]@]+:v[0-9]+\.[0-9]+\.[0-9]+(-[0-9A-Za-z.-]+)?$'
    [[ "$ref" =~ $digest_re ]] && return 0
    [[ "$ref" =~ $tag_re ]] && return 0
    return 1
}

if [ -n "$BASE_IMAGE" ] && ! immutable_image_ref "$BASE_IMAGE"; then
    echo "error: --base-image must use an exact release tag (vX.Y.Z) or a full sha256 digest" >&2
    usage
fi

if [ -n "$CANDIDATE_IMAGE" ] && ! immutable_image_ref "$CANDIDATE_IMAGE"; then
    echo "error: --candidate-image must use an exact release tag (vX.Y.Z) or a full sha256 digest" >&2
    usage
fi

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

step_info() { echo "[INFO] $1"; }
step_pass() { echo "[PASS] $1"; }
step_fail() { echo "[FAIL] $1" >&2; exit 1; }

detect_compose_cmd() {
    if [ -n "${COMPOSE_CMD:-}" ]; then
        echo "$COMPOSE_CMD"
        return
    fi
    if command -v docker >/dev/null 2>&1 && docker compose version >/dev/null 2>&1; then
        echo "docker compose"
        return
    fi
    if command -v podman-compose >/dev/null 2>&1; then
        echo "podman-compose"
        return
    fi
    echo "error: neither 'docker compose' nor 'podman-compose' found on PATH; set COMPOSE_CMD to override." >&2
    exit 1
}
compose_cmd="$(detect_compose_cmd)"

runtime_cmd() {
    # Neither "docker compose" nor "podman-compose" exposes a volume
    # subcommand of its own; volume identification/removal has to go
    # through the underlying single-binary runtime instead.
    local first="${compose_cmd%% *}"
    if [ "$first" = "podman-compose" ]; then
        echo "podman"
    else
        echo "$first"
    fi
}

# --- preconditions: nothing below this point may create anything yet ------

if ! git -C "$REPO_ROOT" rev-parse --verify --quiet "${BASE_REF}^{commit}" >/dev/null; then
    echo "error: --base ref '$BASE_REF' does not resolve to a commit in $REPO_ROOT" >&2
    exit 1
fi
if ! git -C "$REPO_ROOT" rev-parse --verify --quiet "${CANDIDATE_REF}^{commit}" >/dev/null; then
    echo "error: --candidate ref '$CANDIDATE_REF' does not resolve to a commit in $REPO_ROOT" >&2
    exit 1
fi

port_in_use() {
    # A plain connect probe (no lsof/netstat dependency): success means
    # something is already listening on the port compose.yaml publishes,
    # which this drill must refuse to run against.
    (exec 3<>"/dev/tcp/127.0.0.1/${HEALTH_PORT}") 2>/dev/null
}
if port_in_use; then
    echo "error: something is already listening on 127.0.0.1:${HEALTH_PORT}; this drill needs that port free. Stop whatever is using it first." >&2
    exit 1
fi

# A stopped podman machine (or a docker daemon that isn't running) still
# lets "docker compose"/"podman-compose" resolve on PATH; only asking the
# underlying runtime to respond catches that before scratch dirs exist.
runtime="$(runtime_cmd)"
if ! "$runtime" info >/dev/null 2>&1; then
    echo "error: container runtime '$runtime' is not responding -- start it (e.g. the podman machine or the docker daemon) and re-run." >&2
    exit 1
fi

step_pass "preconditions: base/candidate refs resolve, compose command is '$compose_cmd', port ${HEALTH_PORT} is free, runtime '$runtime' is responding"

# --- unique run stamp, scratch layout, and teardown trap -------------------

STAMP="$(date +%s)"
PROJECT="mtdrill${STAMP}"
# Pin the project name for every Compose frontend, so image tags, container
# names and the cleanup patterns agree. It replaces an inherited value, and
# backup/restore children inherit it. COMPOSE_CMD must not contain -p.
export COMPOSE_PROJECT_NAME="$PROJECT"
SCRATCH="$(mktemp -d "${TMPDIR:-/tmp}/upgrade_check.XXXXXX")"
BASE_DIR="$SCRATCH/base/$PROJECT"
CAND_DIR="$SCRATCH/cand/$PROJECT"
DB_IMAGE_CHANGE_BACKUP_ARCHIVE="$SCRATCH/backup/mileage-after-ingest.dump"
mkdir -p "$SCRATCH/http" "$SCRATCH/backup" "$BASE_DIR" "$CAND_DIR"

# $compose_cmd is a two-word string for "docker compose"; deliberately
# unquoted below (matching backup_database.sh/restore_database.sh) so it
# splits into the "docker"/"compose" words instead of being looked up as one
# literal (nonexistent) binary named "docker compose").
compose_in() {
    local dir="$1"; shift
    (cd "$dir" && $compose_cmd "$@")
}

# Every compose invocation against the base checkout -- not just the "up"
# that creates db -- must pass the exact same -f file set for the life of
# this run. Compose treats a *different* file set on a later "up" as a
# config change and silently recreates the drifted service; observed in
# practice, that recreate can drop a sibling container ("up -d app" after
# the db-only override was omitted removed the already-running app
# container instead of leaving it alone). Passing both files everywhere,
# including "down", sidesteps that class of surprise entirely.
compose_base() {
    local files=(-f compose.yaml -f compose.seed-port.override.yml)
    if [ -n "$BASE_IMAGE" ]; then
        files+=(-f compose.base-image.override.yml)
    elif [ -f "$BASE_DIR/compose.build.override.yml" ]; then
        files+=(-f compose.build.override.yml)
    fi
    (cd "$BASE_DIR" && $compose_cmd "${files[@]}" "$@")
}

# Prints the project's app containers, without those of "compose run". Takes -q
# for the running ones or -aq. Not every Compose labels a one-off container.
app_containers() {
    local filters=(--filter "label=com.docker.compose.project=$PROJECT" --filter label=com.docker.compose.service=app)
    local one_off all
    one_off="$("$runtime" ps -aq "${filters[@]}" --filter label=com.docker.compose.oneoff=True)" || return 1
    all="$("$runtime" ps "$1" "${filters[@]}")" || return 1
    awk 'NR == FNR { one_off[$0] = 1; next } $0 != "" && !($0 in one_off)' <(printf '%s\n' "$one_off") - <<< "$all"
}

# Prints the one running db container. Both Compose frontends label services;
# podman-compose ps has no service filter.
db_container() {
    local id
    id="$("$runtime" ps -q --filter "label=com.docker.compose.project=$PROJECT" \
        --filter label=com.docker.compose.service=db)" || return 1
    if [ -z "$id" ] || [ "$(wc -l <<< "$id")" -ne 1 ]; then
        echo "error: expected exactly one running db container for project '$PROJECT'" >&2
        return 1
    fi
    printf '%s\n' "$id"
}

# Docker Compose can start the other side's stopped container again although
# the image is a new one. Only this container goes: --force-recreate can take
# the database with it on podman-compose. Without -f a running app stays.
remove_stopped_app() {
    local id
    id="$(app_containers -aq)" || step_fail "could not list the app containers of project '$PROJECT'"
    [ -n "$id" ] || return 0
    [ "$(wc -l <<< "$id")" -eq 1 ] \
        || step_fail "expected at most one app container for project '$PROJECT'"
    "$runtime" rm "$id" >/dev/null || step_fail "could not remove the stopped app container"
}

start_base_app() {
    remove_stopped_app
    if [ -n "$BASE_IMAGE" ]; then
        compose_base up -d --no-build "$@"
    else
        compose_base up -d --build "$@"
    fi
}

# The candidate's database is up by now and holds the drill's detector lock, so
# starting the app must not touch it. podman-compose 1.3.0 accepts --no-deps
# but ignores it. There an "up" from another checkout replaces the database,
# unless an app container still depends on it. So the step removes the old app
# before it starts the candidate's database, and the lock comes after that.
start_candidate_app() {
    local step="$1" before after
    before="$(db_container)" || step_fail "$step: could not identify the database container"
    if [ -n "$CANDIDATE_IMAGE" ]; then
        compose_cand up -d --no-build --no-deps app
    else
        compose_cand up -d --build --no-deps app
    fi
    after="$(db_container)" || step_fail "$step: could not identify the database container after the candidate app started"
    [ "$before" = "$after" ] \
        || step_fail "$step: starting the candidate app replaced the database container ($before -> $after)"
}

# Same rule as compose_base above: each side keeps its own file set stable for
# every invocation. Source mode opts into a shipped source-build override when
# present; image mode instead appends the generated app-only image override.
compose_cand() {
    local files=(-f compose.yaml -f compose.seed-port.override.yml)
    if [ -n "$CANDIDATE_IMAGE" ]; then
        files+=(-f compose.candidate-image.override.yml)
    elif [ -f "$CAND_DIR/compose.build.override.yml" ]; then
        files+=(-f compose.build.override.yml)
    fi
    (cd "$CAND_DIR" && $compose_cmd "${files[@]}" "$@")
}

remove_stamp_volumes() {
    # The one hazard this script must never risk is deleting a volume that
    # isn't this run's own, so a name is only ever removed after it's been
    # positively discovered (via volume ls, not assumed) to begin with this
    # run's unique project stamp.
    local runtime matches vol
    runtime="$(runtime_cmd)"
    matches="$($runtime volume ls --format '{{.Name}}')" || return 1
    matches="$(printf '%s\n' "$matches" | grep -E "^${PROJECT}_" || true)"
    [ -n "$matches" ] || return 0
    while IFS= read -r vol; do
        [ -z "$vol" ] && continue
        case "$vol" in
            "${PROJECT}"*) ;;
            *)
                echo "error: refusing to remove volume '$vol' -- does not begin with run stamp '$PROJECT'" >&2
                return 1
                ;;
        esac
        echo "Removing disposable volume: $vol"
        if ! "$runtime" volume rm "$vol" >/dev/null; then
            echo "error: could not remove disposable volume $vol; refusing to reuse it" >&2
            return 1
        fi
    done <<< "$matches"
}

remove_stamp_images() {
    # Same discipline as remove_stamp_volumes above: compose builds an image
    # per project that plain "compose down" never removes, so this is the
    # only thing that cleans it up. The two frontends name it differently --
    # podman-compose: "localhost/mtdrill<stamp>_app"; docker compose:
    # "mtdrill<stamp>-app" (no localhost/ prefix, hyphen not underscore).
    # Match only this task's exact app repository, preserving every tag:
    # dropping :dev would make rmi default to an unrelated/missing :latest.
    local runtime matches img
    runtime="$(runtime_cmd)"
    matches="$($runtime image ls --format '{{.Repository}}:{{.Tag}}' 2>/dev/null | LC_ALL=C sort -u || true)"
    [ -n "$matches" ] || return 0
    while IFS= read -r img; do
        [ -z "$img" ] && continue
        case "${img%:*}" in
            "localhost/${PROJECT}_app"|"localhost/${PROJECT}-app"|"${PROJECT}_app"|"${PROJECT}-app") ;;
            *) continue ;;
        esac
        case "${img##*:}" in "<none>"|"") continue ;; esac
        echo "Removing disposable image: $img"
        # Best-effort: an image can still be in use if a prior step failed
        # unusually, and that must not turn a cleanup pass into a hard error.
        "$runtime" rmi "$img" >/dev/null 2>&1 || true
    done <<< "$matches"
}

# --- detector lock ----------------------------------------------------------
# A session of the drill's own holds the app's detector lock exclusively, so
# that no background pass changes a trip before the first comparison. Every
# question about it is cut off in time, so a frontend or psql that hangs can
# neither outlast a deadline nor keep cleanup from finishing.

# Runs a command in a process group of its own, since a Compose frontend runs
# the container client as a child. This shell leads the group and outlives the
# command, so the group id stays the drill's until end_group ends them all. The
# command's status goes to the file $1. Should the drill die, the group ends,
# also while the command runs.
supervise() {
    local result="$1" command status; shift
    set +m
    trap : TERM
    # A drill that died answers kill -0 until its parent has collected it.
    ( trap '' TERM
      while kill -0 "$$" && [[ "$(ps -o stat= -p "$$")" != Z* ]]; do sleep 0.5; done
      kill -KILL 0 ) </dev/null >/dev/null 2>&1 &
    "$@" </dev/null &
    command=$!
    while :; do
        status=0
        wait "$command" || status=$?
        # A signal ends the wait before the command.
        kill -0 "$command" 2>/dev/null || break
    done
    echo "$status" > "$result"
    while :; do sleep 0.5; done
}

# Starts a supervised command, with the file for its status. Sets GROUP_PID.
start_group() {
    set -m
    supervise "$@" &
    GROUP_PID=$!
    set +m
}

# Whether the command itself still runs, whatever it started.
group_command_runs() { [ ! -s "$2" ] && kill -0 "$1" 2>/dev/null; }

# Ends the whole group. Without its leader the id may be another group's by
# now, so nothing is signalled then.
end_group() {
    local pid="$1" result="$2"
    if kill -0 "$pid" 2>/dev/null; then
        if group_command_runs "$pid" "$result"; then
            kill -TERM -- "-$pid" 2>/dev/null || true
            sleep 1
        fi
        kill -KILL -- "-$pid" 2>/dev/null || true
    fi
    wait "$pid" 2>/dev/null || true
}

# Runs a command for at most that many seconds, then prints its output. Fails
# when it had to be ended. The output goes through a file, so that no process
# left behind can keep the caller waiting on a pipe.
bounded() {
    local deadline pid result status=1
    deadline=$(( $(date +%s) + $1 )); shift
    result="$(mktemp "$SCRATCH/bounded.XXXXXX")" || return 1
    # When the output file cannot be opened nothing starts, and the last
    # group's id must not be taken for this one's.
    GROUP_PID=""
    start_group "$result" "$@" > "$result.out" || true
    pid="$GROUP_PID"
    if [ -z "$pid" ]; then
        rm -f -- "$result"
        return 1
    fi
    while group_command_runs "$pid" "$result" && [ "$(date +%s)" -lt "$deadline" ]; do
        sleep 0.05
    done
    if [ -s "$result" ]; then
        status="$(cat "$result")"
    fi
    end_group "$pid" "$result"
    cat "$result.out"
    rm -f -- "$result" "$result.out"
    return "$status"
}

detector_lock_key_of() {
    local key
    key="$(sed -nE 's/^DETECTOR_ADVISORY_LOCK_KEY = (0x[0-9A-Fa-f]+|[0-9]+)([[:space:]].*)?$/\1/p' "$1/app/db.py" 2>/dev/null)" || return 1
    [[ "$key" =~ ^(0x[0-9A-Fa-f]+|[1-9][0-9]*)$ ]] || return 1
    printf '%d\n' "$key"
}

# The sessions of the drill's name that hold the lock, in FROM and WHERE form.
detector_lock_holder_sql() {
    printf '%s' "FROM pg_locks l JOIN pg_stat_activity a ON a.pid = l.pid WHERE a.application_name = '${DETECTOR_LOCK_NAME}' AND a.datname = current_database() AND l.locktype = 'advisory' AND l.objsubid = 1 AND l.classid = $(($1 >> 32)) AND l.objid = $(($1 & 0xFFFFFFFF)) AND l.mode = 'ExclusiveLock' AND l.granted"
}

# Prints the backend that holds the lock, if one does.
detector_lock_holder() {
    local key="$1" seconds="$2" holder
    holder="$(bounded "$seconds" db_query "$CAND_DIR" "SELECT a.pid AS detector_lock_holder $(detector_lock_holder_sql "$key")")" || return 1
    [[ "$holder" =~ ^[1-9][0-9]*$ ]] || return 1
    printf '%s\n' "$holder"
}

detector_lock_is_held() {
    [ -n "$DETECTOR_LOCK_BACKEND" ] \
        && [ "$(detector_lock_holder "$1" "$DETECTOR_LOCK_PROBE_S")" = "$DETECTOR_LOCK_BACKEND" ]
}

hold_detector_lock() {
    local key="$1" deadline left
    DETECTOR_LOCK_KEY="$key"
    DETECTOR_LOCK_BACKEND=""
    # The session ends by itself after half an hour, whatever happens here.
    DETECTOR_LOCK_RESULT="$SCRATCH/detector-lock.status"
    rm -f -- "$DETECTOR_LOCK_RESULT"
    GROUP_PID=""
    start_group "$DETECTOR_LOCK_RESULT" compose_cand exec -T db psql -X -q -At -v ON_ERROR_STOP=1 -U mileage \
        -d "dbname=mileage application_name=${DETECTOR_LOCK_NAME}" \
        -c "SET lock_timeout = '60s'" -c "SELECT pg_advisory_lock(${key})" -c "SELECT pg_sleep(1800)" \
        >"$SCRATCH/detector-lock.log" 2>&1
    DETECTOR_LOCK_CLIENT="$GROUP_PID"
    deadline=$(( $(date +%s) + DETECTOR_LOCK_WAIT_S ))
    while :; do
        left=$(( deadline - $(date +%s) ))
        [ "$left" -gt 0 ] || return 1
        group_command_runs "$DETECTOR_LOCK_CLIENT" "$DETECTOR_LOCK_RESULT" || return 1
        [ "$left" -le "$DETECTOR_LOCK_PROBE_S" ] || left="$DETECTOR_LOCK_PROBE_S"
        if DETECTOR_LOCK_BACKEND="$(detector_lock_holder "$key" "$left")"; then
            return 0
        fi
        DETECTOR_LOCK_BACKEND=""
        sleep 0.2
    done
}

# Ends the session and waits for its client. Only the backend seen holding the
# lock is ended, and only while it still does. Safe to call when none was
# started.
release_detector_lock() {
    local deadline result=0
    [ -n "$DETECTOR_LOCK_CLIENT" ] || return 0
    if [ -n "$DETECTOR_LOCK_BACKEND" ]; then
        bounded "$DETECTOR_LOCK_PROBE_S" db_query "$CAND_DIR" "SELECT count(pg_terminate_backend(a.pid)) AS detector_lock_released $(detector_lock_holder_sql "$DETECTOR_LOCK_KEY") AND a.pid = ${DETECTOR_LOCK_BACKEND}" \
            >/dev/null 2>&1 || result=1
        deadline=$(( $(date +%s) + DETECTOR_LOCK_RELEASE_S ))
        while [ "$result" -eq 0 ] && group_command_runs "$DETECTOR_LOCK_CLIENT" "$DETECTOR_LOCK_RESULT"; do
            [ "$(date +%s)" -lt "$deadline" ] || result=1
            sleep 0.2
        done
    fi
    end_group "$DETECTOR_LOCK_CLIENT" "$DETECTOR_LOCK_RESULT"
    DETECTOR_LOCK_CLIENT=""
    DETECTOR_LOCK_BACKEND=""
    return "$result"
}

cleanup() {
    local exit_code=$?
    release_detector_lock || true
    if [ "$KEEP" -eq 1 ]; then
        echo
        echo "--keep given: leaving containers/volumes/scratch in place for inspection."
        echo "  project:  $PROJECT"
        echo "  scratch:  $SCRATCH"
        echo "  manual teardown: (cd '$BASE_DIR' && $compose_cmd down), then remove any"
        echo "  volume(s) beginning with '$PROJECT' and any image(s) named"
        echo "  'localhost/${PROJECT}_app:*' (podman) or '${PROJECT}-app:*'/'${PROJECT}_app:*' (docker),"
        echo "  then: rm -rf '$SCRATCH'"
        exit "$exit_code"
    fi
    # Same two-file rule as compose_base's own comment, but cleanup can fire
    # before step1 has written the override (e.g. a precondition-adjacent
    # failure after the trap is installed); compose errors on a missing -f
    # file, so fall back to the single-file form until the override exists.
    if [ -d "$BASE_DIR" ]; then
        if [ -f "$BASE_DIR/compose.seed-port.override.yml" ]; then
            compose_base down >/dev/null 2>&1 || true
        else
            compose_in "$BASE_DIR" down >/dev/null 2>&1 || true
        fi
    fi
    "$runtime" rm -f "${PROJECT}-image-check" >/dev/null 2>&1 || true
    remove_stamp_volumes || true
    remove_stamp_images || true
    rm -rf -- "$SCRATCH"
    exit "$exit_code"
}
trap cleanup EXIT

# --- generic helpers ---------------------------------------------------

# Helpers below are shared between the base and candidate checkouts, so they
# take a directory and route through whichever wrapper keeps that
# directory's compose invocations consistent (see compose_base above).
compose_dir() {
    local dir="$1"; shift
    if [ "$dir" = "$BASE_DIR" ]; then
        compose_base "$@"
    else
        compose_cand "$@"
    fi
}

# Backup/restore invoke Compose themselves, including the one-off app used
# for schema-26 role recovery. Keep their image and file set identical too.
run_install_script() {
    local dir="$1" compose_files="compose.yaml:compose.seed-port.override.yml"; shift
    if [ "$dir" = "$BASE_DIR" ] && [ -n "$BASE_IMAGE" ]; then
        compose_files="$compose_files:compose.base-image.override.yml"
    elif [ "$dir" = "$CAND_DIR" ] && [ -n "$CANDIDATE_IMAGE" ]; then
        compose_files="$compose_files:compose.candidate-image.override.yml"
    elif [ -f "$dir/compose.build.override.yml" ]; then
        compose_files="$compose_files:compose.build.override.yml"
    fi
    (cd "$dir" && COMPOSE_FILE="$compose_files" COMPOSE_PATH_SEPARATOR=: COMPOSE_CMD="$compose_cmd" "$@")
}

# Prints one digest over the files below the current directory that the app
# image holds and a restore may use. They are laid out alike in a checkout and
# in the image: the code, migrations, static files and locked requirements, and
# the SQL that role recovery reads, which the code names.
APP_FILES_DIGEST='import hashlib, pathlib, re
paths = [path for root in ("app", "migrations", "static") for path in sorted(pathlib.Path(root).rglob("*"))
         if path.is_file() and "__pycache__" not in path.parts]
paths += sorted(pathlib.Path(".").glob("requirements.*"))
roles = pathlib.Path("app/application_roles.py")
if roles.exists():
    names = set(re.findall(r"\"([a-z]\w*\.sql)\"", roles.read_text()))
    paths += [pathlib.Path("scripts/sql", name) for name in sorted(names)]
digest = hashlib.sha256()
for path in paths:
    digest.update(f"{path}\0{hashlib.sha256(path.read_bytes()).hexdigest()}\n".encode())
print("odograph-app-files", digest.hexdigest())'

published_image() {
    if [ "$1" = "$BASE_DIR" ]; then printf '%s\n' "$BASE_IMAGE"; else printf '%s\n' "$CANDIDATE_IMAGE"; fi
}

published_image_id() {
    "$runtime" image inspect --format '{{.Id}}' "$1"
}

# Sets COMPOSE_APP_IMAGE_ID to the image Compose runs for a checkout, and fails
# unless it holds that checkout's files. Source builds of base and candidate
# share one tag. A published image must also be the very image that was asked
# for. The container is kept until its image was read, since only it shows what
# Compose resolved.
COMPOSE_APP_IMAGE_ID=""
check_compose_app_image() {
    local step="$1" dir="$2" release="$3" subject="$4" published expected output found wanted=""
    local container="${PROJECT}-image-check"
    published="$(published_image "$dir")"
    expected="$(cd "$dir" && python3 -c "$APP_FILES_DIGEST")" \
        || step_fail "$step: could not read the $release app files"
    output="$(compose_dir "$dir" run --name "$container" --no-deps -T app python -c "$APP_FILES_DIGEST")" \
        || step_fail "$step: could not read the files of the $release app image"
    COMPOSE_APP_IMAGE_ID="$("$runtime" inspect --format '{{.Image}}' "$container")" \
        || step_fail "$step: could not read which image Compose ran for the $release"
    if [ -n "$published" ]; then
        wanted="$(published_image_id "$published")" \
            || step_fail "$step: could not read the identity of the published $release image"
    fi
    # The client can return just before the runtime counts the container as over.
    "$runtime" rm -f "$container" >/dev/null \
        || step_fail "$step: could not remove the container that read the $release app image"
    found="$(awk '$1 == "odograph-app-files"' <<< "$output")"
    [ "$found" = "$expected" ] \
        || step_fail "$step: $subject is not the $release's"
    if [ -n "$published" ]; then
        [ -n "$wanted" ] && [ "$COMPOSE_APP_IMAGE_ID" = "$wanted" ] \
            || step_fail "$step: $subject is not the published $release image"
    fi
}

# A restore runs the app image and never builds it.
prepare_app_image() {
    local step="$1" dir="$2" release="$3" published
    published="$(published_image "$dir")"
    if [ -z "$published" ]; then
        compose_dir "$dir" build app >/dev/null \
            || step_fail "$step: could not build the $release app image before the restore"
    fi
    check_compose_app_image "$step" "$dir" "$release" "the app image the restore would use"
    step_pass "$step: the restore uses the $release app image${published:+, $published}"
}

# Fails unless the running app container was made from this side's image, the
# one just built or the published one. Health and a login prove neither.
assert_running_app_image() {
    local step="$1" dir="$2" release="$3" published wanted id running
    published="$(published_image "$dir")"
    if [ -n "$published" ]; then
        wanted="$(published_image_id "$published")" \
            || step_fail "$step: could not read the identity of the published $release image"
    else
        check_compose_app_image "$step" "$dir" "$release" "the app image Compose would start"
        wanted="$COMPOSE_APP_IMAGE_ID"
    fi
    id="$(app_containers -q)" || step_fail "$step: could not list the running app container"
    [ -n "$id" ] && [ "$(wc -l <<< "$id")" -eq 1 ] \
        || step_fail "$step: expected exactly one running app container"
    running="$("$runtime" inspect --format '{{.Image}}' "$id")" \
        || step_fail "$step: could not read the image of the running app"
    [ -n "$wanted" ] && [ "$running" = "$wanted" ] \
        || step_fail "$step: the running app uses image $running, not the $release's $wanted"
    step_pass "$step: the running app uses the $release image"
}

db_query() {
    local dir="$1"; shift
    compose_dir "$dir" exec -T db psql -U mileage -d mileage -Atc "$@"
}

wait_for_healthz() {
    local timeout_s="$1" deadline
    deadline=$(( $(date +%s) + timeout_s ))
    while [ "$(date +%s)" -lt "$deadline" ]; do
        if [ "$(curl -sS -m 5 -o /dev/null -w '%{http_code}' "${BASE_URL}/healthz" 2>/dev/null)" = "200" ]; then
            return 0
        fi
        sleep 2
    done
    return 1
}

wait_for_pg_ready() {
    local dir="$1" timeout_s="$2" deadline
    deadline=$(( $(date +%s) + timeout_s ))
    while [ "$(date +%s)" -lt "$deadline" ]; do
        # TCP probe, not a socket one: same init-phase race
        # scripts/restore_database.sh guards against. On a fresh volume,
        # postgres's temporary init-phase server (initdb/PostGIS setup)
        # listens only on the unix socket; probing 127.0.0.1 only succeeds
        # once the final, TCP-listening server has replaced it.
        if compose_dir "$dir" exec -T db pg_isready -h 127.0.0.1 -p 5432 -U mileage -d mileage >/dev/null 2>&1; then
            return 0
        fi
        sleep 2
    done
    return 1
}

wait_for_detected_trip() {
    local dir="$1" device="$2" timeout_s="$3" deadline count
    deadline=$(( $(date +%s) + timeout_s ))
    while [ "$(date +%s)" -lt "$deadline" ]; do
        count="$(db_query "$dir" \
            "SELECT count(*) FROM trips WHERE device = '${device}' AND source = 'detected'")"
        [ "${count:-0}" -ge 1 ] && return 0
        sleep 5
    done
    return 1
}

# A detector run stores last_run_at as its start time minus a margin equal to
# the default debounce, so the run that ingest triggers can leave its newest
# points just past the watermark. A restored archive in that state makes the
# app re-detect the tail on startup, which rewrites stay and trip rows. The
# watermark is per device from schema 26 on, checked only for devices the
# detector would run; before that, one row covers all points.
wait_for_detector_settled() {
    local dir="$1" timeout_s="$2" deadline sql
    if [ "$BASE_SCHEMA_VERSION" -ge 26 ]; then
        sql="SELECT NOT EXISTS (SELECT 1 FROM tracking_devices d JOIN detector_state s ON s.account_id = d.account_id AND s.tracking_device_id = d.id JOIN points p ON p.account_id = d.account_id AND p.tracking_device_id = d.id WHERE d.enabled AND d.revoked_at IS NULL AND p.received_at > coalesce(s.last_run_at, '-infinity')) AS detector_settled"
    else
        sql="SELECT s.last_run_at IS NOT NULL AND s.last_run_at >= coalesce((SELECT max(received_at) FROM points), '-infinity') AS detector_settled FROM detector_state s WHERE s.id = 1"
    fi
    deadline=$(( $(date +%s) + timeout_s ))
    while :; do
        [ "$(db_query "$dir" "$sql")" = t ] && return 0
        [ "$(date +%s)" -lt "$deadline" ] || return 1
        sleep 2
    done
}

# A run that starts within the margin of the newest point leaves that point
# past its own watermark, so step 2 restarts the app only after the margin
# (RUN_OVERLAP_MARGIN in app/detector/runner.py) plus a little slack.
DETECTOR_OVERLAP_MARGIN_S=60
wait_for_overlap_margin() {
    local dir="$1" timeout_s="$2" deadline sql
    sql="SELECT coalesce(max(received_at), '-infinity') < now() - interval '$((DETECTOR_OVERLAP_MARGIN_S + 5)) seconds' AS overlap_margin_passed FROM points"
    deadline=$(( $(date +%s) + timeout_s ))
    while :; do
        [ "$(db_query "$dir" "$sql")" = t ] && return 0
        [ "$(date +%s)" -lt "$deadline" ] || return 1
        sleep 2
    done
}

# Prints the DETECTOR_VERSION a checked-out tree ships.
detector_version_of() {
    local file="$1/app/detector/runner.py" version
    version="$(sed -nE 's/^DETECTOR_VERSION = ([0-9]+)([[:space:]].*)?$/\1/p' "$file" 2>/dev/null)" || return 1
    [ -n "$version" ] && [ "$(printf '%s\n' "$version" | wc -l | tr -d '[:space:]')" -eq 1 ] || return 1
    printf '%s\n' "$version"
}

# The runner stores detector_version only when a device's full reprocess
# commits, so no eligible device left on another version proves the startup
# reprocess finished. Eligibility mirrors the candidate's runner: workers run
# enabled accounts only (enabled_principals in app/account_workers.py), and
# _PENDING_DEVICES_SQL in app/detector/runner.py picks the devices. Its
# watermark clause is left out: a point ingested just before the upgrade may
# still sit inside the overlap margin.
wait_for_detector_reprocessed() {
    local dir="$1" version="$2" schema="$3" timeout_s="$4" deadline sql
    if [ "$schema" -ge 26 ]; then
        sql="SELECT NOT EXISTS (SELECT 1 FROM accounts a JOIN tracking_devices d ON d.account_id = a.id JOIN detector_state s ON s.account_id = d.account_id AND s.tracking_device_id = d.id WHERE a.is_enabled AND d.enabled AND d.revoked_at IS NULL AND s.detector_version <> ${version} AND (s.last_run_at IS NOT NULL OR s.detector_version <> 0 OR EXISTS (SELECT 1 FROM points p WHERE p.account_id = d.account_id AND p.tracking_device_id = d.id) OR EXISTS (SELECT 1 FROM trips t WHERE t.account_id = d.account_id AND t.tracking_device_id = d.id AND t.source = 'detected' AND NOT t.imported) OR EXISTS (SELECT 1 FROM trip_boundary_overrides o WHERE o.account_id = d.account_id AND o.tracking_device_id = d.id))) AS detector_reprocessed"
    else
        sql="SELECT s.detector_version = ${version} AS detector_reprocessed FROM detector_state s WHERE s.id = 1"
    fi
    deadline=$(( $(date +%s) + timeout_s ))
    while :; do
        [ "$(db_query "$dir" "$sql")" = t ] && return 0
        [ "$(date +%s)" -lt "$deadline" ] || return 1
        sleep 2
    done
}

print_detector_watermark() {
    local dir="$1" step="$2" line
    while IFS= read -r line; do
        step_info "$step: detector_state $line"
    done < <(db_query "$dir" "SELECT to_jsonb(s) FROM detector_state s ORDER BY 1" || true)
    while IFS= read -r line; do
        step_info "$step: newest received_at $line"
    done < <(db_query "$dir" "SELECT device, max(received_at) FROM points GROUP BY 1 ORDER BY 1" || true)
}

env_value() {
    local file="$1" key="$2" value
    if ! value="$(grep -m1 "^${key}=" "$file" | cut -d= -f2-)"; then
        echo "error: required environment key '$key' is missing from '$file'" >&2
        return 1
    fi
    printf '%s\n' "$value"
}

set_env_value() {
    local file="$1" key="$2" value="$3" updated
    updated="$(mktemp "$SCRATCH/env.XXXXXX")"
    awk -v key="$key" 'index($0, key "=") != 1 { print }' "$file" > "$updated"
    printf '%s=%s\n' "$key" "$value" >> "$updated"
    chmod 600 "$updated"
    mv "$updated" "$file"
}

auth_env_matches() {
    local key base_value candidate_value
    for key in OIDC_ISSUER OIDC_CLIENT_ID OIDC_CLIENT_SECRET; do
        base_value="$(env_value "$BASE_DIR/.env" "$key")" || return 1
        candidate_value="$(env_value "$CAND_DIR/.env" "$key")" || return 1
        [ -n "$base_value" ] || return 1
        [ "$base_value" = "$candidate_value" ] || return 1
    done
}

oidc_env_loaded() {
    # These names must expand inside the app container, not in this script.
    # shellcheck disable=SC2016
    compose_dir "$1" exec -T app sh -c \
        '[ -n "$OIDC_ISSUER" ] && [ -n "$OIDC_CLIENT_ID" ] && [ -n "$OIDC_CLIENT_SECRET" ]' \
        >/dev/null
}

find_free_port() {
    python3 - <<'PYEOF'
import socket
s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
s.bind(("127.0.0.1", 0))
print(s.getsockname()[1])
s.close()
PYEOF
}

schema_version() {
    db_query "$1" \
        "SELECT COALESCE(max(version), 0) FROM schema_migrations"
}

# Reads one migration number per line and prints them as one ascending line.
# Fails on no numbers, a repeated number, or anything that is not one.
version_set() {
    local versions
    versions="$(sort -n)" || return 1
    awk '
        !/^[0-9]+$/ || length($0) > 9 || seen[$0 + 0]++ { bad = 1 }
        { set = set (NR > 1 ? " " : "") ($0 + 0) }
        END { if (bad) exit 1; print set }
    ' <<< "$versions"
}

ledger_versions() {
    local versions
    versions="$(db_query "$1" "SELECT version FROM schema_migrations")" || return 1
    version_set <<< "$versions"
}

tree_versions() {
    local path name versions=""
    for path in "$1"/migrations/*.sql; do
        name="${path##*/}"
        versions="$versions${name%%_*}"$'\n'
    done
    version_set <<< "${versions%$'\n'}"
}

# An image from before known_migrations knows the files it ships. The closing
# word shows that nothing was cut off.
image_versions() {
    local output versions
    output="$(compose_cand exec -T app python -c 'from app import db
if hasattr(db, "known_migrations"):
    known = db.known_migrations()
else:
    known = [int(path.name.split("_", 1)[0]) for path in db.MIGRATIONS_DIR.glob("*.sql")]
print("odograph-known-migrations", *known, "end")')" || return 1
    versions="$(awk '
        $1 == "odograph-known-migrations" {
            answers++
            if ($NF != "end") bad = 1
            for (i = 2; i < NF; i++) print $i
        }
        END { if (answers != 1 || bad) exit 1 }
    ' <<< "$output")" || return 1
    version_set <<< "$versions"
}

candidate_versions() {
    if [ -n "$CANDIDATE_IMAGE" ]; then
        image_versions
    else
        tree_versions "$CAND_DIR"
    fi
}

# Compares the whole ledger, since its newest number and its length can both
# be right while a migration is missing.
assert_ledger_is() {
    local step="$1" dir="$2" expected="$3" release="$4" applied
    applied="$(ledger_versions "$dir")" \
        || step_fail "$step: could not read the applied migrations"
    [ "$applied" = "$expected" ] \
        || step_fail "$step: the applied migrations ($applied) are not the $release's ($expected)"
}

count_points() {
    db_query "$1" \
        "SELECT count(*) FROM points WHERE device = '$2'"
}

administrator_email() {
    local dir="$1" has_accounts
    has_accounts="$(db_query "$dir" "SELECT to_regclass('accounts') IS NOT NULL")"
    if [ "$has_accounts" = "t" ]; then
        db_query "$dir" "SELECT email FROM accounts ORDER BY id"
    else
        db_query "$dir" "SELECT email FROM local_admin ORDER BY id"
    fi
}

# Prints the SQL key array removed from one exact-row table's rows. A listed
# column is dropped only when the base predates it; otherwise both sides have
# it and it is compared like any other column.
exact_row_dropped_keys() {
    local table="$1" entry field rule since keys="'account_id', 'tracking_device_id'"
    for entry in "${INTENDED_DIFFERENCES[@]}"; do
        IFS='|' read -r _ field rule since _ <<< "$entry"
        if [ "$rule" = new-default ] && [ "${field%%.*}" = "$table" ] && [ "$BASE_SCHEMA_VERSION" -lt "$since" ]; then
            keys="$keys, '${field#*.}'"
        fi
    done
    printf 'ARRAY[%s]' "$keys"
}

# The manifest ends with the trip record and what a person removed or reshaped,
# read by the same script an operator runs. The capture stays in records/ under
# the manifest's name.
append_trip_record() {
    local dir="$1" outfile="$2" name
    name="$(basename "$outfile" .txt)"
    # shellcheck disable=SC2086 # "docker compose" is two words
    run_install_script "$dir" python3 "$REPO_ROOT/scripts/trip_record.py" trips \
        --dir "$SCRATCH/records" --name "$name" -- \
        $compose_cmd exec -T db psql -U mileage -d mileage >/dev/null || return 1
    cat "$SCRATCH/records/$name.trips" >> "$outfile"
}

# schema_version is its own manifest section so a migration's expected
# difference across an upgrade is trivial to isolate from the rest of the
# diff (see strip_schema_version_section / assert_data_manifests_equal
# below); every other comparison in this drill is base-to-base and expects
# the whole file, schema_version included, to match byte-for-byte.
capture_manifest() {
    local dir="$1" outfile="$2" table
    {
        echo "== schema_version =="
        schema_version "$dir"

        echo "== administrator =="
        administrator_email "$dir"

        echo "== trips_by_source_category =="
        db_query "$dir" \
            "SELECT source::text, category::text, count(*), round(coalesce(sum(distance_m),0)::numeric, -2) FROM trips GROUP BY 1, 2 ORDER BY 1, 2"

        echo "== trip_points =="
        db_query "$dir" \
            "SELECT device, source::text, point_count, (path IS NOT NULL) FROM trips ORDER BY device, started_at, id"

        echo "== places =="
        db_query "$dir" \
            "SELECT name, kind::text, round(radius_m::numeric, 0) FROM places ORDER BY name"

        echo "== tag_rules =="
        db_query "$dir" \
            "SELECT coalesce(a_kind::text,'-'), (a_place IS NOT NULL), coalesce(b_kind::text,'-'), (b_place IS NOT NULL), category::text FROM tag_rules ORDER BY 1, 2, 3, 4, 5"

        echo "== vehicles =="
        db_query "$dir" \
            "SELECT name, coalesce(make,'-'), coalesce(model,'-'), is_default, active FROM vehicles ORDER BY name, id"

        echo "== expenses =="
        db_query "$dir" \
            "SELECT category::text, treatment::text, count(*), round(coalesce(sum(amount),0)::numeric, 0) FROM expenses GROUP BY 1, 2 ORDER BY 1, 2"

        echo "== odometer_readings =="
        db_query "$dir" \
            "SELECT count(*), round(coalesce(min(odometer_m),0)::numeric, -3), round(coalesce(max(odometer_m),0)::numeric, -3) FROM odometer_readings"

        echo "== trip_boundary_overrides =="
        db_query "$dir" \
            "SELECT kind::text, count(*) FROM trip_boundary_overrides GROUP BY 1 ORDER BY 1"

        echo "== reference_rows =="
        db_query "$dir" \
            "SELECT 'mileage_rates', count(*) FROM mileage_rates ORDER BY 1"

        echo "== worker_ledgers =="
        db_query "$dir" \
            "SELECT 'geocode_cache', count(*) FROM geocode_cache
             UNION ALL SELECT 'raw_messages', count(*) FROM raw_messages
             UNION ALL SELECT 'nudge_delivery_windows', count(*) FROM nudge_delivery_windows
             UNION ALL SELECT 'odometer_reminder_windows', count(*) FROM odometer_reminder_windows
             UNION ALL SELECT 'email_deliveries', count(*) FROM email_deliveries
             ORDER BY 1"

        # Exact synthetic rows catch geometry, IDs, foreign keys, exclusions,
        # labels and human edits that aggregate totals alone can conceal.
        # New nullable columns, the ownership columns and the listed defaulted
        # columns (see INTENDED_DIFFERENCES) are expected additions.
        for table in trips points stays places tag_rules vehicles expenses odometer_readings trip_boundary_overrides; do
            echo "== exact_${table} =="
            db_query "$dir" \
                "SELECT jsonb_strip_nulls(to_jsonb(t) - $(exact_row_dropped_keys "$table")) FROM $table t ORDER BY id"
        done
        echo "== exact_mileage_rates =="
        db_query "$dir" \
            "SELECT to_jsonb(r) - 'account_id' FROM mileage_rates r ORDER BY year"
        echo "== exact_reference_mileage_rates =="
        db_query "$dir" \
            "SELECT to_jsonb(r) FROM reference_mileage_rates r ORDER BY year"
    } > "$outfile"
    append_trip_record "$dir" "$outfile" || step_fail "could not capture the trip record for $(basename "$outfile")"
}

verify_ownership_upgrade() {
    local dir="$1" version="$2" credential_count credential_filter before after
    [ "$version" -ge 26 ] || return 0
    compose_dir "$dir" exec -T app python -m app.application_roles verify \
        || step_fail "step 7: account security contract did not validate"
    credential_filter="c.kind = 'legacy'"
    if [ "$BASE_SCHEMA_VERSION" -ge 26 ]; then
        credential_filter="c.kind = 'device' AND c.basic_username = '${INGEST_USERNAME}'"
    fi
    credential_count="$(db_query "$dir" \
        "SELECT count(*) FROM ingest_credentials c JOIN accounts a ON a.id = c.account_id WHERE a.email = '${ADMIN_EMAIL}' AND $credential_filter AND c.revoked_at IS NULL")"
    [ "$credential_count" = "1" ] \
        || step_fail "step 7: original ingest credential was not preserved exactly once"
    before="$(count_points "$dir" "$POSTRESTORE_DEVICE")"
    ingest_one_point "$INGEST_PASSWORD" "$POSTRESTORE_DEVICE" \
        || step_fail "step 7: original ingest credential was rejected after ownership migration"
    after="$(count_points "$dir" "$POSTRESTORE_DEVICE")"
    [ "$after" -eq "$((before + 1))" ] \
        || step_fail "step 7: migrated tracker did not accept a new point ($before -> $after)"
    step_pass "step 7: account security contract validated and original tracker credentials still ingest"
}

# The exact-row comparison cannot see the listed defaulted columns, so check
# them directly. No candidate code path changes them on an untouched trip:
# geocode_generation moves only with endpoint, place or device changes, and a
# nonzero snap_capacity_needed_bytes is written together with
# snap_attempted_at. Either would already fail the exact-row comparison.
verify_defaulted_additions() {
    local dir="$1" version="$2" step="${3:-step 7a}" entry field rule table column default since mismatched checked=""
    for entry in "${INTENDED_DIFFERENCES[@]}"; do
        IFS='|' read -r _ field rule since default <<< "$entry"
        [ "$rule" = new-default ] || continue
        table="${field%%.*}"
        column="${field#*.}"
        if [ "$BASE_SCHEMA_VERSION" -ge "$since" ] || [ "$version" -lt "$since" ]; then
            continue
        fi
        mismatched="$(db_query "$dir" \
            "SELECT count(*) FILTER (WHERE $column IS DISTINCT FROM $default) FROM $table")"
        [ "$mismatched" = "0" ] \
            || step_fail "$step: $mismatched $table row(s) do not hold the $column default ($default) after upgrade"
        checked="$checked $table.$column"
    done
    [ -z "$checked" ] || step_pass "$step: upgraded rows hold the defaults of added columns:$checked"
}

assert_manifests_equal() {
    local a="$1" b="$2" desc="$3"
    if diff -u "$a" "$b" > "$SCRATCH/last-manifest-diff.txt"; then
        step_pass "$desc"
    else
        echo "manifest mismatch ($desc):" >&2
        cat "$SCRATCH/last-manifest-diff.txt" >&2
        step_fail "$desc"
    fi
}

# schema_version legitimately changes across an upgrade that runs a
# migration, so step 7 (the only caller that spans an upgrade) can't reuse
# assert_manifests_equal's whole-file diff; it checks schema_version
# separately against the migrations the candidate knows instead. This strips
# just that one section before comparing everything else, so every data
# section still has to match byte-for-byte.
strip_schema_version_section() {
    awk '
        /^== schema_version ==$/ { skip = 1; next }
        skip && /^== / { skip = 0 }
        skip { next }
        { print }
    ' "$1"
}

assert_data_manifests_equal() {
    local a="$1" b="$2" desc="$3" a_data b_data
    a_data="$(mktemp "$SCRATCH/manifest-data.XXXXXX")"
    b_data="$(mktemp "$SCRATCH/manifest-data.XXXXXX")"
    strip_schema_version_section "$a" > "$a_data"
    strip_schema_version_section "$b" > "$b_data"
    assert_manifests_equal "$a_data" "$b_data" "$desc"
}

# Writes the two manifests to compare after an upgrade: the base rows as the
# listed differences say the candidate should hold them, and the candidate's.
# A row the candidate did not change as listed, and every other row, still has
# to match.
apply_intended_differences() {
    local base="$1" candidate="$2" version="$3" base_out="$4" candidate_out="$5"
    local entry rule since active=()
    for entry in "${INTENDED_DIFFERENCES[@]}"; do
        IFS='|' read -r _ _ rule since _ <<< "$entry"
        # new-default is handled by exact_row_dropped_keys and
        # verify_defaulted_additions.
        [ "$rule" != new-default ] || continue
        if [ "$BASE_SCHEMA_VERSION" -lt "$since" ] && [ "$version" -ge "$since" ]; then
            active+=("$entry")
        fi
    done
    python3 - "$base" "$candidate" "$base_out" "$candidate_out" ${active[@]+"${active[@]}"} <<'PYEOF'
import json
import sys
from decimal import Decimal

def section_rows(lines, wanted):
    section = None
    for index, line in enumerate(lines):
        if line.startswith("== ") and line.endswith(" =="):
            section = line[3:-3]
        elif section == wanted and line.strip():
            yield index, json.loads(line, parse_float=Decimal)

def july_2026_rate(section, value):
    # Rows pair by position; an added or lost row is left for the comparison.
    for (i, old), (j, new) in zip(list(section_rows(base, section)), list(section_rows(candidate, section))):
        if (old["year"] != 2026 or old["rate_per_mi"] != Decimal("0.7250")
                or old["rate_h2_per_mi"] is not None):
            continue
        old.update(rate_h2_per_mi=Decimal(value), h2_start_month=7)
        for lines, index, row in ((base, i, old), (candidate, j, new)):
            row.pop("updated_at", None)
            # repr keeps each value's type and exact digits.
            lines[index] = repr(sorted(row.items()))

RULES = {"july-2026-rate": july_2026_rate}

base_path, candidate_path, base_out, candidate_out, *entries = sys.argv[1:]
# JSON strings may hold other characters that Python counts as line ends.
def read_lines(path):
    with open(path, encoding="utf-8", newline="") as manifest:
        return manifest.read().removesuffix("\n").split("\n")

base, candidate = read_lines(base_path), read_lines(candidate_path)
for entry in entries:
    _area, field, rule, _since, value = entry.split("|")
    if rule not in RULES:
        raise SystemExit(f"unknown rule in the intended differences: {entry}")
    RULES[rule]("exact_" + field.split(".")[0], value)
for path, lines in ((base_out, base), (candidate_out, candidate)):
    with open(path, "w", encoding="utf-8", newline="") as manifest:
        manifest.write("\n".join(lines) + "\n")
PYEOF
}

# A full reprocess, by the replay or after a DETECTOR_VERSION change, stamps
# each detected trip with detector_version and updated_at, and recreates every
# stay with a new id. Only those fields are removed, from both sides alike, and
# stays are sorted by content; every other value still has to match.
strip_reprocess_fields() {
    python3 - "$1" <<'PYEOF'
import json
import sys

class Number(str):
    """A JSON number kept as its exact source text."""

def row_text(value):
    # Keeps JSON types and exact number text, so 1200.50, 1200.5 and
    # "1200.50" all stay distinct; only key order is normalised.
    if isinstance(value, Number):
        return str(value)
    if isinstance(value, dict):
        return "{" + ", ".join(
            json.dumps(key, ensure_ascii=False) + ": " + row_text(value[key])
            for key in sorted(value)) + "}"
    if isinstance(value, list):
        return "[" + ", ".join(row_text(item) for item in value) + "]"
    return json.dumps(value, ensure_ascii=False)

section = None
stays = []
out = []
sys.stdout.reconfigure(encoding="utf-8", newline="")
# JSON strings may hold other characters that Python counts as line ends.
with open(sys.argv[1], encoding="utf-8", newline="") as manifest:
    lines = manifest.read().removesuffix("\n").split("\n")
for line in lines + [None]:
    if line is None or (line.startswith("== ") and line.endswith(" ==")):
        if section == "exact_stays":
            out.extend(sorted(stays))
            stays = []
        if line is None:
            break
        section = line[3:-3]
        out.append(line)
        continue
    if section in ("exact_trips", "exact_stays") and line.strip():
        row = json.loads(line, parse_float=Number, parse_int=Number)
        if section == "exact_stays":
            row.pop("id", None)
            stays.append(row_text(row))
            continue
        if row.get("source") == "detected":
            row.pop("detector_version", None)
            row.pop("updated_at", None)
        line = row_text(row)
    out.append(line)
for line in out:
    print(line)
PYEOF
}

assert_reprocessed_data_manifests_equal() {
    local a="$1" b="$2" desc="$3" a_data b_data
    a_data="$(mktemp "$SCRATCH/manifest-data.XXXXXX")"
    b_data="$(mktemp "$SCRATCH/manifest-data.XXXXXX")"
    strip_schema_version_section "$a" > "$SCRATCH/manifest-strip.txt"
    strip_reprocess_fields "$SCRATCH/manifest-strip.txt" > "$a_data" \
        || step_fail "$desc: could not normalise $a"
    strip_schema_version_section "$b" > "$SCRATCH/manifest-strip.txt"
    strip_reprocess_fields "$SCRATCH/manifest-strip.txt" > "$b_data" \
        || step_fail "$desc: could not normalise $b"
    assert_manifests_equal "$a_data" "$b_data" "$desc"
}

# --- HTTP helpers for setup/signup flows and local login --------------------
# Both /setup, /signup, and /login/local check a session-bound CSRF token
# carried as a hidden form field (app/auth.py's check_form_csrf), so each
# flow needs its own GET (to mint the session + read the token) before its POST.

csrf_from_html() {
    grep -o 'name="csrf_token" value="[^"]*"' "$1" | head -n1 | sed -E 's/.*value="([^"]*)".*/\1/'
}

signup_local_admin() {
    local email="$1" password="$2"
    local jar html headers csrf status home_status
    jar="$(mktemp "$SCRATCH/http/signup-cookies.XXXXXX")"
    html="$(mktemp "$SCRATCH/http/signup-get.XXXXXX")"
    headers="$(mktemp "$SCRATCH/http/signup-post-headers.XXXXXX")"
    curl -sS -m 8 -c "$jar" -o "$html" "${BASE_URL}/signup"
    csrf="$(csrf_from_html "$html")"
    [ -n "$csrf" ] || { echo "error: could not read csrf token from /signup" >&2; return 1; }
    status="$(curl -sS -m 8 -o "$SCRATCH/http/signup-post.html" -D "$headers" -w '%{http_code}' \
        -c "$jar" -b "$jar" \
        --data-urlencode "email=${email}" \
        --data-urlencode "password=${password}" \
        --data-urlencode "password_confirm=${password}" \
        --data-urlencode "csrf_token=${csrf}" \
        "${BASE_URL}/signup")"
    [ "$status" = "303" ] || return 1
    grep -Eiq '^location:[[:space:]]*/[[:space:]]*(\r)?$' "$headers" || return 1
    home_status="$(curl -sS -m 8 -b "$jar" -o "$SCRATCH/http/signup-home.html" \
        -w '%{http_code}' "${BASE_URL}/")"
    [ "$home_status" = "200" ]
}

setup_local_admin() {
    local admin_token="$1" email="$2" password="$3"
    local jar html csrf status
    jar="$(mktemp "$SCRATCH/http/setup-cookies.XXXXXX")"
    html="$(mktemp "$SCRATCH/http/setup-get.XXXXXX")"
    curl -sS -m 8 -c "$jar" -o "$html" "${BASE_URL}/setup"
    csrf="$(csrf_from_html "$html")"
    [ -n "$csrf" ] || { echo "error: could not read csrf token from /setup" >&2; return 1; }
    status="$(curl -sS -m 8 -o "$SCRATCH/http/setup-post.html" -w '%{http_code}' \
        -c "$jar" -b "$jar" \
        --data-urlencode "token=${admin_token}" \
        --data-urlencode "email=${email}" \
        --data-urlencode "password=${password}" \
        --data-urlencode "password_confirm=${password}" \
        --data-urlencode "csrf_token=${csrf}" \
        "${BASE_URL}/setup")"
    [ "$status" = "303" ]
}

# The optional third argument is the cookie jar that keeps the new session.
login_local_admin() {
    local email="$1" password="$2" jar="${3:-}"
    local html csrf status
    [ -n "$jar" ] || jar="$(mktemp "$SCRATCH/http/login-cookies.XXXXXX")"
    html="$(mktemp "$SCRATCH/http/login-get.XXXXXX")"
    curl -sS -m 8 -c "$jar" -o "$html" "${BASE_URL}/login"
    csrf="$(csrf_from_html "$html")"
    [ -n "$csrf" ] || { echo "error: could not read csrf token from /login" >&2; return 1; }
    status="$(curl -sS -m 8 -o "$SCRATCH/http/login-post.html" -w '%{http_code}' \
        -c "$jar" -b "$jar" \
        --data-urlencode "email=${email}" \
        --data-urlencode "password=${password}" \
        --data-urlencode "csrf_token=${csrf}" \
        "${BASE_URL}/login/local")"
    [ "$status" = "303" ]
}

# One archive is restored twice, both times finalized by the base release, and
# another of the same state once by the candidate. No sign-in from before a
# restore may work after it, though the session secret never changes. Accounts
# and their versions exist from schema 20 on.
tracks_account_versions() { [ "$BASE_SCHEMA_VERSION" -ge 20 ]; }

capture_account_versions() {
    db_query "$1" "SELECT id, auth_version FROM accounts ORDER BY id" > "$2"
}

# Fails unless both files name the same accounts and every version in the
# second is at least 1,000,000,000 above the first.
account_versions_advanced() {
    awk -F '|' '
        NF != 2 || $1 !~ /^[0-9]+$/ || $2 !~ /^[0-9]+$/ { bad = 1; next }
        FNR == NR { before[$1] = $2; expected++; next }
        !($1 in before) || $2 - before[$1] < 1000000000 { bad = 1 }
        { seen++ }
        END { exit bad || !expected || seen != expected }
    ' "$1" "$2"
}

# Fails when any account has the same version in both files.
account_versions_differ() {
    awk -F '|' '
        FNR == NR { first[$1] = $2 ""; next }
        first[$1] == $2 "" { same = 1 }
        END { exit same }
    ' "$1" "$2"
}

# Prints accepted for a signed-in page, refused for the redirect to the login
# page that a signed-out browser gets, else what came instead.
session_state() {
    local answer
    answer="$(curl -sS -m 8 -b "$1" -o /dev/null -w '%{http_code} %{redirect_url}' "${BASE_URL}/")" || return 1
    case "$answer" in
        "200 ") echo accepted ;;
        "303 ${BASE_URL}/login") echo refused ;;
        *) echo "HTTP $answer" ;;
    esac
}

# API credentials exist from schema 48 on.
issues_api_credentials() { [ "$BASE_SCHEMA_VERSION" -ge 48 ]; }

mobile_signin_offered() {
    curl -sS -m 8 "${BASE_URL}/api/v1/capabilities" \
        | python3 -c 'import json, sys; sys.exit(json.load(sys.stdin)["mobile_signin_available"] is not True)'
}

# Signs a synthetic app in with the running release's own code and keeps the
# pair for curl in $2.header and $2.json.
issue_api_credentials() {
    local dir="$1"; shift
    (
        umask 077
        compose_dir "$dir" exec -T app python - api-credentials "$ADMIN_EMAIL" > "$1" <<'PYEOF'
import asyncio
import json
import os
import sys

from app.account_context import control_connection
from app.accounts import get_account_by_email
from app.api_grants import create_grant
from app.application_roles import application_role_pools

async def main():
    async with application_role_pools(os.environ["DATABASE_URL"]) as pools:
        async with control_connection(pools.control) as conn:
            account = await get_account_by_email(conn, sys.argv[2])
            issued = await create_grant(conn, account["id"], account["auth_version"], "upgrade drill")
    print("Authorization: Bearer " + issued.access_token)
    print(json.dumps({"grant_type": "refresh_token", "refresh_token": issued.refresh_token}))

asyncio.run(main())
PYEOF
        sed -n 1p "$1" > "$1.header"
        sed -n 2p "$1" > "$1.json"
        rm -f -- "$1"
        [ -s "$1.header" ] && [ -s "$1.json" ]
    )
}

# Asks the API with the given curl arguments. Prints accepted for a 200, refused
# for exactly the status and error code in $1, else what came instead. The
# answer may hold tokens, so it stays in the pipe.
api_state() {
    local refusal="$1" answer; shift
    answer="$(curl -sS -m 8 -w '\n%{http_code}' "$@" | python3 -c '
import json, sys
body, _, status = sys.stdin.read().rpartition("\n")
try:
    code = json.loads(body)["error"]["code"]
except (ValueError, KeyError, TypeError):
    code = "without an error code"
print("accepted" if status == "200" else f"{status} {code}")')" || return 1
    if [ "$answer" = "$refusal" ]; then answer=refused; fi
    echo "$answer"
}

api_access_state() {
    api_state "401 invalid_token" -H "@$1.header" "${BASE_URL}/api/v1/me"
}

# An access token expires within minutes, a refresh token does not, so only
# this shows that a restore ended the sign-in. An accepted token is spent.
api_refresh_state() {
    api_state "400 invalid_grant" -H 'Content-Type: application/json' --data "@$1.json" \
        "${BASE_URL}/api/v1/auth/token"
}

# Prints the grant an API access token belongs to. Fails when none is named.
api_grant_id() {
    curl -sS -m 8 -f -H "@$1.header" "${BASE_URL}/api/v1/me" | python3 -c '
import json, sys
grant = json.load(sys.stdin)["grant_id"]
if not isinstance(grant, str) or not grant.strip():
    sys.exit("error: the API names no grant for the access token")
print(grant)'
}

# Spends the refresh token and keeps the new pair in its place.
renew_api_credentials() {
    (
        umask 077
        curl -sS -m 8 -f -H 'Content-Type: application/json' --data "@$1.json" \
            -o "$1" "${BASE_URL}/api/v1/auth/token" || exit 1
        python3 - "$1" <<'PYEOF' || exit 1
import json
import sys

path = sys.argv[1]
tokens = json.load(open(path))
with open(path + ".header", "w") as header:
    header.write("Authorization: Bearer " + tokens["access_token"] + "\n")
with open(path + ".json", "w") as body:
    json.dump({"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"]}, body)
PYEOF
        rm -f -- "$1"
    )
}

# Issues API credentials under NAME and shows that this very grant works: it
# refreshes, and the new pair reads the account. That pair is the one kept. No
# request has spent its refresh token, so a later refusal is not the answer to
# a reused one. The grant's id is kept in api-NAME.grant.
issue_working_api_credentials() {
    local step="$1" dir="$2" pair="$SCRATCH/http/api-$3" when="$4"
    issue_api_credentials "$dir" "$pair" \
        || step_fail "$step: could not issue API credentials $when"
    renew_api_credentials "$pair" \
        || step_fail "$step: a live API refresh token was not accepted"
    [ "$(api_access_state "$pair")" = accepted ] \
        || step_fail "$step: the API credentials issued $when do not work"
    api_grant_id "$pair" > "$pair.grant" \
        || step_fail "$step: could not read the grant of the API credentials issued $when"
}

# Signs a browser and an app in under NAME, and shows that both work.
issue_sign_ins() {
    local step="$1" dir="$2" name="$3" password="$4"
    if tracks_account_versions; then
        login_local_admin "$ADMIN_EMAIL" "$password" "$SCRATCH/http/session-$name" \
            || step_fail "$step: local admin sign-in $name failed"
        [ "$(session_state "$SCRATCH/http/session-$name")" = accepted ] \
            || step_fail "$step: the session signed in $name does not work"
    fi
    if issues_api_credentials; then
        issue_working_api_credentials "$step" "$dir" "$name" "$name"
    fi
}

# Fails unless the session and the API credentials of every NAME are refused.
assert_sign_ins_refused() {
    local step="$1" when="$2" name; shift 2
    for name in "$@"; do
        if tracks_account_versions; then
            [ "$(session_state "$SCRATCH/http/session-$name")" = refused ] \
                || step_fail "$step: session-$name was not refused $when"
        fi
        if issues_api_credentials; then
            [ "$(api_access_state "$SCRATCH/http/api-$name")" = refused ] \
                || step_fail "$step: the api-$name access token was not refused $when"
            [ "$(api_refresh_state "$SCRATCH/http/api-$name")" = refused ] \
                || step_fail "$step: the api-$name refresh token was not refused $when"
        fi
    done
}

# Fails unless this restore gave every account a version of its own: far above
# the archived one, and unlike the one each earlier restore named here gave.
assert_restored_account_versions() {
    local step="$1" dir="$2" name="$3" earlier; shift 3
    tracks_account_versions || return 0
    capture_account_versions "$dir" "$SCRATCH/versions-$name.txt"
    account_versions_advanced "$SCRATCH/versions-archived.txt" "$SCRATCH/versions-$name.txt" \
        || step_fail "$step: the restore did not advance every account version by at least 1,000,000,000"
    for earlier in "$@"; do
        account_versions_differ "$SCRATCH/versions-$earlier.txt" "$SCRATCH/versions-$name.txt" \
            || step_fail "$step: two restores of one archive gave an account the same version"
    done
}

# Fails unless the original tracker login still stores a point.
assert_ingest_accepted() {
    local step="$1" dir="$2" before after
    before="$(count_points "$dir" "$POSTRESTORE_DEVICE")"
    ingest_one_point "$INGEST_PASSWORD" "$POSTRESTORE_DEVICE" \
        || step_fail "$step: the original ingest credential was rejected after the restore"
    after="$(count_points "$dir" "$POSTRESTORE_DEVICE")"
    [ "$after" -eq "$((before + 1))" ] \
        || step_fail "$step: the restored tracker did not accept a new point ($before -> $after)"
}

# Posts a form as the signed-in administrator. Prints the response body, and
# fails unless the status is a success.
post_form() {
    local jar="$1" csrf="$2" path="$3" status body field fields=(); shift 3
    for field in "$@"; do
        fields+=(--data-urlencode "$field")
    done
    body="$(mktemp "$SCRATCH/http/post-form.XXXXXX")"
    status="$(curl -sS -m 60 -b "$jar" -H "X-CSRF-Token: ${csrf}" -o "$body" -w '%{http_code}' \
        "${fields[@]}" "${BASE_URL}${path}")" || return 1
    case "$status" in
        2??) cat "$body" ;;
        *) echo "error: POST $path answered HTTP $status" >&2; return 1 ;;
    esac
}

# Reads what the edits below need: the seeded device's detected trips in order,
# and the point nearest the middle of the first one.
SEEDED_EDITS_SQL="WITH seeded AS (
    SELECT id, account_id, tracking_device_id, started_at, ended_at, distance_m,
        row_number() OVER (ORDER BY started_at) AS place
    FROM trips WHERE device = 'QA-IPHONE' AND source = 'detected')
SELECT json_build_object(
    'trips', (SELECT json_agg(json_build_object('id', id, 'started_at', started_at, 'ended_at', ended_at,
        'distance_m', distance_m) ORDER BY place) FROM seeded),
    'split_point', (SELECT json_build_object('id', p.id, 'at', p.recorded_at) FROM points p JOIN seeded s
        ON s.place = 1 AND p.account_id = s.account_id AND p.tracking_device_id = s.tracking_device_id
        AND p.recorded_at > s.started_at AND p.recorded_at < s.ended_at
        ORDER BY abs(extract(epoch FROM (p.recorded_at - s.started_at) - (s.ended_at - p.recorded_at))), p.id
        LIMIT 1)) AS seeded_edits"

# The seed has a deletion and manual trips. This adds, through the base
# release's own routes, the other edits an upgrade has to keep, each on trips
# of its own. What they must look like from here on is kept in
# seeded-edits.json for assert_seeded_edits.
seed_user_edits() {
    local jar="$SCRATCH/http/seed-edits" html csrf plan="$SCRATCH/http/seed-plan.json" merged
    local split point first second noted other_vehicle other_driver expense snapped distance
    login_local_admin "$ADMIN_EMAIL" "$ADMIN_PASSWORD" "$jar" || return 1
    html="$(mktemp "$SCRATCH/http/seed-page.XXXXXX")"
    curl -sS -m 30 -b "$jar" -o "$html" "${BASE_URL}/trips" || return 1
    csrf="$(sed -nE 's/.*"X-CSRF-Token": "([^"]+)".*/\1/p' "$html" | head -n1)"
    [ -n "$csrf" ] || { echo "error: could not read the csrf token of the trips page" >&2; return 1; }
    db_query "$BASE_DIR" "$SEEDED_EDITS_SQL" > "$plan" || return 1
    read -r split point first second noted other_vehicle other_driver expense snapped distance < <(
        python3 - "$plan" <<'PYEOF'
import json
import sys

plan = json.load(open(sys.argv[1]))
trips = plan["trips"]
if len(trips) != 17 or plan["split_point"] is None:
    raise SystemExit(f"the seed has {len(trips)} detected trips and not the expected 17")
chosen = [trips[n]["id"] for n in (2, 3, 1, 11, 12, 5, 7)]
print(trips[0]["id"], plan["split_point"]["id"], *chosen, round(trips[7]["distance_m"] * 1.05, 1))
PYEOF
    )
    [ -n "${distance:-}" ] || return 1

    post_form "$jar" "$csrf" "/trips/$split/split" "point_id=$point" >/dev/null || return 1
    merged="$(post_form "$jar" "$csrf" /trips/merge_selected "trip_ids=$first" "trip_ids=$second" \
        "notes=Drill: two legs, one visit")" || return 1
    post_form "$jar" "$csrf" "/trips/$noted/notes" "notes=Drill: picked up supplies" >/dev/null || return 1
    post_form "$jar" "$csrf" "/trips/$other_vehicle/exclusion" "exclusion=not_my_vehicle" >/dev/null || return 1
    post_form "$jar" "$csrf" "/trips/$other_driver/exclusion" "exclusion=not_deductible" >/dev/null || return 1
    post_form "$jar" "$csrf" "/trips/$expense/expenses" "category=parking" "amount=7.25" \
        "treatment=fully_business" "notes=Drill: garage" >/dev/null || return 1
    # Snapping is off, so no route stores a snapped distance. The columns are
    # those app/snap.py writes for a match.
    [ "$(db_query "$BASE_DIR" "WITH snapped AS (UPDATE trips SET path_snapped = path, distance_snapped_m = ${distance}, snap_status = 'ok', snapped_at = now(), snap_attempted_at = now(), snap_capacity_needed_bytes = 0 WHERE id = ${snapped} AND path IS NOT NULL AND distance_m <> ${distance} RETURNING 1) SELECT count(*) AS snapped_trips FROM snapped")" = 1 ] \
        || return 1

    python3 - "$plan" "$merged" "$distance" > "$SCRATCH/seeded-edits.json" <<'PYEOF'
import json
import sys

plan, merged, distance = json.load(open(sys.argv[1])), json.loads(sys.argv[2]), float(sys.argv[3])
trips = plan["trips"]
json.dump({
    "split": {"from": trips[0]["started_at"], "at": plan["split_point"]["at"], "to": trips[0]["ended_at"]},
    "merged": {"trip_id": merged["trip_id"], "started_at": trips[2]["started_at"],
               "ended_at": trips[3]["ended_at"], "notes": "Drill: two legs, one visit"},
    "inner": [trips[2]["ended_at"], trips[3]["started_at"]],
    "trips": [
        {"trip_id": trips[1]["id"], "notes": "Drill: picked up supplies"},
        {"trip_id": trips[11]["id"], "exclusion": "not_my_vehicle"},
        {"trip_id": trips[12]["id"], "exclusion": "not_deductible"},
        {"trip_id": trips[7]["id"], "distance_m": trips[7]["distance_m"], "displayed_distance_m": distance},
    ],
    "expense_trip_id": trips[5]["id"],
}, sys.stdout)
PYEOF
}

# Fails unless the trip record holds every edit above. It reads the record and
# not the tables, so it holds for any schema the record can be read from.
assert_seeded_edits() {
    python3 - "$SCRATCH/seeded-edits.json" "$SCRATCH/records/$1.trips" <<'PYEOF'
import json
import sys

expected = json.load(open(sys.argv[1]))
sections = {}
for line in open(sys.argv[2], encoding="utf-8", newline="").read().removesuffix("\n").split("\n"):
    if line.startswith("== "):
        rows = sections.setdefault(line[3:-3], [])
    else:
        rows.append(json.loads(line))
trips = [trip for trip in sections["trip_record"] if trip["device"] == "QA-IPHONE"]
by_id = {trip["trip_id"]: trip for trip in trips}
spans = {(trip["started_at"], trip["ended_at"]) for trip in trips}
edges = {edge for span in spans for edge in span}
problems = []
split = expected["split"]
if not {(split["from"], split["at"]), (split["at"], split["to"])} <= spans or (split["from"], split["to"]) in spans:
    problems.append("the split trip is not two trips")
if edges & set(expected["inner"]):
    problems.append("the merged trips are apart again")
for wanted in [expected["merged"], *expected["trips"]]:
    trip = by_id.get(wanted["trip_id"], {})
    problems += [f"trip {wanted['trip_id']}: {field} is {trip.get(field)!r}, not {value!r}"
                 for field, value in wanted.items() if trip.get(field) != value]
expenses = by_id.get(expected["expense_trip_id"], {}).get("expenses", [])
if [(expense["category"], float(expense["amount"])) for expense in expenses] != [("parking", 7.25)]:
    problems.append("the linked expense is missing from its trip")
missing = {"discard", "suppress", "force"} - {row["kind"] for row in sections["removed_or_reshaped"]}
if missing:
    problems.append(f"no {', '.join(sorted(missing))} is in force")
for problem in problems:
    print(problem, file=sys.stderr)
sys.exit(bool(problems))
PYEOF
}

login_page_offers_oidc() {
    local html
    html="$(mktemp "$SCRATCH/http/login-oidc.XXXXXX")"
    curl -sS -m 8 -o "$html" "${BASE_URL}/login"
    grep -q 'href="/login/oidc"' "$html"
}

rotate_candidate_password() {
    local account_id
    account_id="$(compose_cand exec -T app python -m app.manage_account list-accounts \
        | awk -F '\t' -v email="$ADMIN_EMAIL" '$2 == email { print $1 }')"
    [ -n "$account_id" ] || return 1
    printf 'yes\n%s\n%s\n' "$ROTATED_PASSWORD" "$ROTATED_PASSWORD" \
        | compose_cand exec -T app python -m app.manage_account reset-password "$account_id" \
            >/dev/null
}

ingest_one_point() {
    local ingest_password="$1" device="$2" status
    # Same illustrative Golden Gate Park coordinate scripts/send_test_track.sh
    # already uses -- not tied to any operator's real location.
    status="$(curl -sS -m 8 -o "$SCRATCH/http/ingest-post.json" -w '%{http_code}' \
        -u "${INGEST_USERNAME}:${ingest_password}" \
        -H 'Content-Type: application/json' \
        --data-binary "{\"_type\":\"location\",\"tid\":\"${device}\",\"lat\":37.76940,\"lon\":-122.48300,\"tst\":$(date +%s),\"acc\":10}" \
        "${BASE_URL}/ingest")"
    [ "$status" = "200" ]
}

issue_synthetic_tracking_credentials() {
    local credentials="$SCRATCH/http/tracking-credentials.json"
    # Use the normal restricted account API, only after checking the one
    # known synthetic account. The secret output stays in private scratch.
    if ! compose_base exec -T app python - > "$credentials" <<'PYEOF'
import asyncio
import json
import os

from app.account_context import AccountPool, AccountPrincipal, control_connection
from app.accounts import get_account_by_email
from app.application_roles import application_role_pools
from app.capacity import AdmissionManager
from app.tracking import create_device

async def main():
    async with application_role_pools(os.environ["DATABASE_URL"]) as pools:
        async with control_connection(pools.control) as conn:
            account = await get_account_by_email(conn, "development@localhost.invalid")
            count = (await (await conn.execute("SELECT count(*) FROM accounts")).fetchone())[0]
            if count != 1 or account is None or not account["is_enabled"]:
                raise RuntimeError("tracker issuance requires the sole synthetic development account")
        principal = AccountPrincipal(
            account["id"], account["is_enabled"], account["auth_version"])
        pool = AccountPool(pools.runtime, principal)
        # Issuing a credential does blocking work that needs an operation owner.
        async with AdmissionManager().operation("background", principal=principal):
            async with pool.connection() as conn:
                issued = [await create_device(conn, label) for label in ("test", "postrestore-check")]
        print(json.dumps([[item.username, item.secret] for item in issued]))

asyncio.run(main())
PYEOF
    then
        step_fail "step 2: could not issue synthetic tracking credentials"
    fi
    chmod 600 "$credentials"
    TEST_TRACKING_USERNAME="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))[0][0])' "$credentials")"
    TEST_TRACKING_SECRET="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))[0][1])' "$credentials")"
    INGEST_USERNAME="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))[1][0])' "$credentials")"
    INGEST_PASSWORD="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))[1][1])' "$credentials")"
    rm -f -- "$credentials"
}

seed_python_bin() {
    # scripts/dev_seed.py imports the app package directly (no install
    # step), so any interpreter with psycopg on its path works; the repo's
    # own dev virtualenv already satisfies that on a maintainer workstation
    # set up per the project's own testing instructions.
    local venv_python="$REPO_ROOT/.venv/bin/python"
    if [ -x "$venv_python" ] && "$venv_python" -c "import psycopg" >/dev/null 2>&1; then
        echo "$venv_python"
        return 0
    fi
    if command -v python3 >/dev/null 2>&1 && python3 -c "import psycopg" >/dev/null 2>&1; then
        command -v python3
        return 0
    fi
    echo "error: no Python with psycopg available to run dev_seed.py (set up $REPO_ROOT/.venv per the project's testing instructions)." >&2
    exit 1
}

write_seed_port_override() {
    local dir="$1" port="$2"
    cat > "$dir/compose.seed-port.override.yml" <<EOF
services:
  db:
    ports:
      - "127.0.0.1:${port}:5432"
EOF
}

write_candidate_image_override() {
    local image_quoted
    image_quoted="${CANDIDATE_IMAGE//\'/\'\'}"
    cat > "$CAND_DIR/compose.candidate-image.override.yml" <<EOF
services:
  app:
    image: '${image_quoted}'
    pull_policy: always
EOF
}

capture_db_service_config() {
    local dir="$1" outfile="$2" config_file
    config_file="$(mktemp "$SCRATCH/compose-config.XXXXXX")"
    compose_dir "$dir" config > "$config_file"
    python3 - "$config_file" "$outfile" <<'PYEOF'
import pathlib
import sys

source = pathlib.Path(sys.argv[1]).read_text(encoding="utf-8").removesuffix("\n").split("\n")
start = None
for index, line in enumerate(source):
    if line.rstrip() == "  db:":
        start = index
        break
if start is None:
    raise SystemExit("rendered Compose config has no db service")

captured = []
for line in source[start:]:
    if captured and line.strip() and len(line) - len(line.lstrip()) <= 2:
        break
    captured.append(line.rstrip())
pathlib.Path(sys.argv[2]).write_text("\n".join(captured).rstrip() + "\n")
PYEOF
}

rendered_db_image() {
    # Compose frontends differ in whether they quote the rendered value.
    sed -nE 's/^[[:space:]]+image:[[:space:]]*//p' "$1" | sed -E "s/^(['\"])(.*)\1\$/\2/"
}

assert_stable_db_service() {
    local flag="--database-image-${DATABASE_IMAGE_MODE}"
    local base_image candidate_image base_without_image candidate_without_image
    capture_db_service_config "$BASE_DIR" "$SCRATCH/base-db-service.yml"
    capture_db_service_config "$CAND_DIR" "$SCRATCH/candidate-db-service.yml"
    if diff -u "$SCRATCH/base-db-service.yml" "$SCRATCH/candidate-db-service.yml" \
        > "$SCRATCH/db-service-diff.txt"; then
        if [ -n "$DATABASE_IMAGE_MODE" ]; then
            echo "error: $flag requires a changed db image" >&2
            return 1
        fi
        step_pass "step 1: base/candidate rendered db service definitions match"
        return 0
    fi

    if [ -z "$DATABASE_IMAGE_MODE" ]; then
        echo "error: base and candidate rendered db service definitions differ:" >&2
        cat "$SCRATCH/db-service-diff.txt" >&2
        echo "error: this generic drill requires a stable db service; use a release-specific operations migration plan." >&2
        return 1
    fi

    if ! base_image="$(rendered_db_image "$SCRATCH/base-db-service.yml")" \
        || ! candidate_image="$(rendered_db_image "$SCRATCH/candidate-db-service.yml")" \
        || [ -z "$base_image" ] || [ -z "$candidate_image" ] \
        || [ "$(printf '%s\n' "$base_image" | wc -l | tr -d '[:space:]')" -ne 1 ] \
        || [ "$(printf '%s\n' "$candidate_image" | wc -l | tr -d '[:space:]')" -ne 1 ]; then
        echo "error: $flag requires one rendered db image in each service" >&2
        return 1
    fi
    base_without_image="$SCRATCH/base-db-service-without-image.yml"
    candidate_without_image="$SCRATCH/candidate-db-service-without-image.yml"
    sed -E '/^[[:space:]]+image:[[:space:]]*/d' "$SCRATCH/base-db-service.yml" > "$base_without_image"
    sed -E '/^[[:space:]]+image:[[:space:]]*/d' "$SCRATCH/candidate-db-service.yml" > "$candidate_without_image"
    if ! diff -u "$base_without_image" "$candidate_without_image" \
        > "$SCRATCH/db-service-diff.txt"; then
        echo "error: $flag permits only the rendered db image change; other db service definitions differ:" >&2
        cat "$SCRATCH/db-service-diff.txt" >&2
        return 1
    fi
    if [ "$base_image" = "$candidate_image" ]; then
        echo "error: $flag was requested but the rendered db image did not change" >&2
        return 1
    fi
    step_pass "step 1: rendered db service differs only by image ($base_image -> $candidate_image)"
    if [ "$DATABASE_IMAGE_MODE" = swap ]; then
        assert_same_database_identity "$base_image" "$candidate_image"
    fi
}

# The candidate's own probe is the artifact under test, as with backup and
# restore. Probing runs each image without a volume, before anything starts.
assert_same_database_identity() {
    local base_image="$1" candidate_image="$2" probe="$CAND_DIR/scripts/db_image_identity.sh"
    local base_identity candidate_identity
    if [ ! -x "$probe" ]; then
        echo "error: --database-image-swap needs the candidate's scripts/db_image_identity.sh" >&2
        return 1
    fi
    if ! base_identity="$(CONTAINER_RUNTIME="$runtime" "$probe" "$base_image")" \
        || [ -z "$base_identity" ]; then
        echo "error: could not determine the database identity of the base image $base_image" >&2
        return 1
    fi
    if ! candidate_identity="$(CONTAINER_RUNTIME="$runtime" "$probe" "$candidate_image")" \
        || [ -z "$candidate_identity" ]; then
        echo "error: could not determine the database identity of the candidate image $candidate_image" >&2
        return 1
    fi
    if [ "$base_identity" != "$candidate_identity" ]; then
        echo "error: --database-image-swap requires the same database identity:" >&2
        echo "  base:      $base_identity" >&2
        echo "  candidate: $candidate_identity" >&2
        echo "error: a database image whose versions change needs --database-image-migration." >&2
        return 1
    fi
    step_pass "step 1: base and candidate db images report the same database identity ($base_identity)"
}

capture_db_image_identity() {
    local outfile="$2" container_id image_id
    container_id="$(db_container)" || return 1
    image_id="$($runtime inspect --format '{{.Image}}' "$container_id" | tr -d '[:space:]')" || return 1
    [ -n "$image_id" ] || {
        echo "error: no db image identity was returned for container '$container_id'" >&2
        return 1
    }
    {
        printf 'container_id=%s\n' "$container_id"
        printf 'image_id=%s\n' "$image_id"
    } > "$outfile"
}

db_image_identity_value() {
    sed -n 's/^image_id=//p' "$1"
}

assert_db_image_identity_equal() {
    local expected_file="$1" actual_file="$2" description="$3"
    local expected actual
    expected="$(db_image_identity_value "$expected_file")"
    actual="$(db_image_identity_value "$actual_file")"
    [ -n "$expected" ] || step_fail "$description: expected db image identity is empty"
    [ -n "$actual" ] || step_fail "$description: actual db image identity is empty"
    [ "$expected" = "$actual" ] || step_fail "$description: expected image '$expected', got '$actual'"
    step_pass "$description: image identity $actual"
}

# --- drill steps -------------------------------------------------------

step_materialize() {
    git -C "$REPO_ROOT" archive "$BASE_REF" | tar -x -C "$BASE_DIR"
    git -C "$REPO_ROOT" archive "$CANDIDATE_REF" | tar -x -C "$CAND_DIR"
    if [ "$IMAGE_ONLY" -eq 1 ]; then
        # The candidate tree still supplies the backup/restore scripts and
        # migrations; only the install's own compose.yaml is the base's. Step 1
        # copies the base .env as in every mode.
        cp "$BASE_DIR/compose.yaml" "$CAND_DIR/compose.yaml"
        step_info "image-only: candidate stage uses the base ($BASE_REF) compose.yaml; only the app image changes"
    fi
    # With --candidate-image the candidate tree is the image's own revision.
    BASE_DETECTOR_VERSION="$(detector_version_of "$BASE_DIR")" \
        || step_fail "materialize: could not read DETECTOR_VERSION from the base app/detector/runner.py"
    CANDIDATE_DETECTOR_VERSION="$(detector_version_of "$CAND_DIR")" \
        || step_fail "materialize: could not read DETECTOR_VERSION from the candidate app/detector/runner.py"
    step_pass "materialized base ($BASE_REF -> $BASE_DIR) and candidate ($CANDIDATE_REF -> $CAND_DIR)"
}

step1_base_up() {
    (cd "$BASE_DIR" && ./scripts/generate_env.sh) >/dev/null
    # A base whose example lists INITIAL_ADMIN_SIGNUP supports browser signup,
    # whatever its shipped default. Enable it for the step 2 bootstrap; a base
    # without the key keeps its own bootstrap capability.
    if env_value "$BASE_DIR/.env" INITIAL_ADMIN_SIGNUP >/dev/null 2>&1; then
        set_env_value "$BASE_DIR/.env" INITIAL_ADMIN_SIGNUP 1
    fi
    OIDC_CLIENT_SECRET="$(python3 -c 'import secrets; print(secrets.token_hex(32))')"
    set_env_value "$BASE_DIR/.env" OIDC_ISSUER "$OIDC_ISSUER"
    set_env_value "$BASE_DIR/.env" OIDC_CLIENT_ID "$OIDC_CLIENT_ID"
    set_env_value "$BASE_DIR/.env" OIDC_CLIENT_SECRET "$OIDC_CLIENT_SECRET"
    # Both sides also share the generated SESSION_SECRET from here on, so a
    # refused session was ended by a restore and not by another secret.
    set_env_value "$BASE_DIR/.env" MOBILE_SIGNIN 1
    cp "$BASE_DIR/.env" "$CAND_DIR/.env"
    auth_env_matches \
        || step_fail "step 1: complete synthetic OIDC configuration was not preserved into the candidate environment"

    # scripts/dev_seed.py (step 2) refuses any --database-url whose host
    # isn't loopback, and the canonical compose.yaml never publishes db's
    # port -- app only ever reaches it by the compose network hostname
    # "db". Publishing a throwaway loopback port here lets dev_seed.py run
    # exactly as designed (real migrations, real detector) instead of
    # reimplementing its seed data by hand; nothing later in this drill
    # ever connects to db via this port.
    SEED_PORT="$(find_free_port)"
    write_seed_port_override "$BASE_DIR" "$SEED_PORT"
    # Identical override in the candidate checkout too, purely so its -f
    # file set matches the base checkout's (see compose_base above) --
    # nothing reads the port from this copy.
    write_seed_port_override "$CAND_DIR" "$SEED_PORT"

    if [ -n "$BASE_IMAGE" ]; then
        local base_image_quoted
        base_image_quoted="${BASE_IMAGE//\'/\'\'}"
        cat > "$BASE_DIR/compose.base-image.override.yml" <<EOF
services:
  app:
    image: '${base_image_quoted}'
    pull_policy: always
EOF
    fi
    if [ -n "$CANDIDATE_IMAGE" ]; then
        write_candidate_image_override
    fi
    assert_stable_db_service \
        || step_fail "step 1: base/candidate db service definitions are not stable"

    start_base_app db app
    wait_for_healthz 240 || step_fail "step 1: base install did not become healthy at ${BASE_URL}/healthz"
    assert_running_app_image "step 1" "$BASE_DIR" "base release"
    if [ -n "$DATABASE_IMAGE_MODE" ]; then
        capture_db_image_identity "$BASE_DIR" "$SCRATCH/base-db-before-image-change.txt" \
            || step_fail "step 1: could not capture the original base db image identity"
        step_pass "step 1: captured original base db container/image identity"
    fi
    oidc_env_loaded "$BASE_DIR" \
        || step_fail "step 1: base app did not receive the complete synthetic OIDC configuration"
    step_pass "step 1: base ($BASE_REF) up and healthy with complete synthetic OIDC configuration at ${BASE_URL}"
}

step2_seed() {
    local admin_token initial_admin_signup bootstrap_mode seed_url seed_python account_count
    if admin_token="$(env_value "$BASE_DIR/.env" ADMIN_TOKEN 2>/dev/null)"; then
        :
    else
        admin_token=""
    fi
    if initial_admin_signup="$(env_value "$BASE_DIR/.env" INITIAL_ADMIN_SIGNUP 2>/dev/null)"; then
        :
    else
        initial_admin_signup=""
    fi
    if [ -n "$admin_token" ]; then
        bootstrap_mode="setup"
    elif [ "$initial_admin_signup" = "1" ]; then
        bootstrap_mode="signup"
    else
        step_fail "step 2: base provides no scriptable administrator bootstrap (need ADMIN_TOKEN or INITIAL_ADMIN_SIGNUP=1)"
    fi
    if ! POSTGRES_PASSWORD="$(env_value "$BASE_DIR/.env" POSTGRES_PASSWORD)"; then
        step_fail "step 2: missing required POSTGRES_PASSWORD in base environment"
    fi
    BASE_SCHEMA_VERSION="$(schema_version "$BASE_DIR")"
    if [ "$BASE_SCHEMA_VERSION" -lt 26 ] && ! INGEST_PASSWORD="$(env_value "$BASE_DIR/.env" INGEST_PASSWORD)"; then
        step_fail "step 2: missing required INGEST_PASSWORD in base environment"
    fi
    if [ "$BASE_SCHEMA_VERSION" -lt 26 ]; then
        INGEST_USERNAME="$(env_value "$BASE_DIR/.env" INGEST_USERNAME 2>/dev/null || printf owntracks)"
    fi
    ADMIN_PASSWORD="$(python3 -c 'import secrets; print(secrets.token_urlsafe(18))')"

    if [ "$bootstrap_mode" = "setup" ]; then
        setup_local_admin "$admin_token" "$ADMIN_EMAIL" "$ADMIN_PASSWORD" \
            || step_fail "step 2: /setup did not create the local administrator"
        login_page_offers_oidc \
            || step_fail "step 2: legacy base login did not offer OIDC with complete configuration"
        step_pass "step 2a: local admin created via the token-gated /setup flow and legacy OIDC login is offered"
    else
        signup_local_admin "$ADMIN_EMAIL" "$ADMIN_PASSWORD" \
            || step_fail "step 2: /signup did not create an authenticated local administrator session"
        account_count="$(db_query "$BASE_DIR" \
            "SELECT count(*) FROM accounts WHERE email = '${ADMIN_EMAIL}' AND password_hash IS NOT NULL")"
        [ "$account_count" = "1" ] \
            || step_fail "step 2: /signup did not create the administrator account exactly once"
        step_pass "step 2a: local admin created via the capability-gated /signup flow and authenticated session confirmed"
    fi

    # app is stopped for the duration of seeding: its own background
    # detector scheduler could otherwise grab the same per-run advisory
    # lock dev_seed.py's run_once() needs, turning a rare race into an
    # occasional spurious failure.
    compose_base stop app >/dev/null
    seed_python="$(seed_python_bin)"
    seed_url="postgresql://mileage:${POSTGRES_PASSWORD}@127.0.0.1:${SEED_PORT}/mileage"
    "$seed_python" "$BASE_DIR/scripts/dev_seed.py" --database-url "$seed_url" --wipe \
        || step_fail "step 2: dev_seed.py failed to seed reference data"
    compose_base up -d app >/dev/null
    wait_for_healthz 120 || step_fail "step 2: app did not come back healthy after seeding"
    step_pass "step 2b: reference data (2 vehicles, expenses, odometer readings, places, tag rules, manual trips, a discard override) seeded via dev_seed.py"

    # dev_seed.py truncates points/stays/trips, so the real detected trip
    # below is sent only after seeding -- sending it first would have had
    # dev_seed.py's --wipe erase it again.
    if [ "$BASE_SCHEMA_VERSION" -ge 26 ]; then
        issue_synthetic_tracking_credentials
        BASE_URL="$BASE_URL" ODOGRAPH_TRACKING_USERNAME="$TEST_TRACKING_USERNAME" \
            ODOGRAPH_TRACKING_SECRET="$TEST_TRACKING_SECRET" "$BASE_DIR/scripts/send_test_track.sh" \
            || step_fail "step 2: send_test_track.sh failed with the issued test-device login"
    else
        BASE_URL="$BASE_URL" INGEST_PASSWORD="$INGEST_PASSWORD" "$BASE_DIR/scripts/send_test_track.sh" \
            || step_fail "step 2: send_test_track.sh failed"
    fi
    wait_for_detected_trip "$BASE_DIR" test 240 \
        || step_fail "step 2: no detected trip appeared for device 'test' within the debounce window"
    step_pass "step 2c: a real detected trip (with points/geometry) captured via send_test_track.sh"

    seed_user_edits \
        || step_fail "step 2: could not add the merge, split, notes, exclusions, linked expense and snapped distance"
    step_pass "step 2c: a merge, a split, notes, both exclusions, a linked expense and a snapped distance added to the seed"

    # The detector runs once on startup. Restarting only once the newest point
    # is a full overlap margin old lets that run's watermark cover it, so the
    # archive in step 4 cannot make a restored app rewrite rows.
    wait_for_overlap_margin "$BASE_DIR" 90 \
        || step_fail "step 2d: newest received point did not age past the ${DETECTOR_OVERLAP_MARGIN_S} s detector overlap margin within 90 s"
    compose_base stop app >/dev/null
    compose_base up -d app >/dev/null
    wait_for_healthz 120 || step_fail "step 2: app did not come back healthy after the detector restart"
    wait_for_detector_settled "$BASE_DIR" 60 \
        || step_fail "step 2d: detector watermark is behind a received point after restart; a restored archive would re-detect the tail"
    step_pass "step 2d: detector restarted and its watermark covers every received point"
}

step3_manifest_before() {
    print_detector_watermark "$BASE_DIR" "step 3"
    capture_manifest "$BASE_DIR" "$SCRATCH/manifest-before.txt"
    assert_seeded_edits manifest-before \
        || step_fail "step 3: the seeded edits are not in the trip record"
    step_pass "step 3: captured the semantic manifest before backup, with every seeded edit in it"
    if tracks_account_versions; then
        capture_account_versions "$BASE_DIR" "$SCRATCH/versions-archived.txt"
        login_local_admin "$ADMIN_EMAIL" "$ADMIN_PASSWORD" "$SCRATCH/http/session-before-backup" \
            || step_fail "step 3: local admin sign-in before the backup failed"
        [ "$(session_state "$SCRATCH/http/session-before-backup")" = accepted ] \
            || step_fail "step 3: the session signed in before the backup does not work"
    fi
    if issues_api_credentials; then
        mobile_signin_offered || step_fail "step 3: the base does not offer mobile sign-in"
        issue_working_api_credentials "step 3" "$BASE_DIR" before-backup "before the backup"
    fi
}

step4_backup_and_verify() {
    BACKUP_ARCHIVE="$SCRATCH/backup/mileage.dump"
    # The candidate's own backup/restore scripts are the artifact under
    # test, invoked by absolute path from the candidate materialization
    # but run with the base install as the live target, exactly as an
    # operator upgrading from base to candidate would run them.
    run_install_script "$BASE_DIR" "$CAND_DIR/scripts/backup_database.sh" --output "$BACKUP_ARCHIVE" \
        || step_fail "step 4: backup_database.sh failed"
    run_install_script "$BASE_DIR" "$CAND_DIR/scripts/restore_database.sh" --verify-only "$BACKUP_ARCHIVE" \
        || step_fail "step 4: restore_database.sh --verify-only rejected the archive it just produced"
    step_pass "step 4: online backup produced and verified via the candidate's backup/restore scripts"
    BASE_RELEASE_ARCHIVE="$SCRATCH/backup/base-release.dump"
    run_install_script "$BASE_DIR" "$BASE_DIR/scripts/backup_database.sh" --output "$BASE_RELEASE_ARCHIVE" \
        || step_fail "step 4: the base release's own backup_database.sh failed"
    step_pass "step 4: the base release's own backup script made an archive for step 9"
}

step5_destroy_and_restore() {
    compose_base down
    remove_stamp_volumes
    compose_base up -d db
    # First-init PostGIS provisioning on a fresh volume can run well past a
    # minute, more so under CPU emulation.
    wait_for_pg_ready "$BASE_DIR" 180 || step_fail "step 5: fresh db did not become ready"
    prepare_app_image "step 5" "$BASE_DIR" "base release"
    run_install_script "$BASE_DIR" "$CAND_DIR/scripts/restore_database.sh" "$BACKUP_ARCHIVE" \
        || step_fail "step 5: restore_database.sh failed against the fresh volume"
    capture_manifest "$BASE_DIR" "$SCRATCH/manifest-after-restore.txt"
    assert_manifests_equal "$SCRATCH/manifest-before.txt" "$SCRATCH/manifest-after-restore.txt" \
        "step 5: semantic manifest matches after destroy + fresh-volume restore"
    assert_restored_account_versions "step 5" "$BASE_DIR" first-restore
}

step6_post_restore_check() {
    local before after
    # app is rebuilt on every "up" for either checkout: base and candidate
    # share one project name and therefore one image tag, so without
    # --build here this would silently keep running whatever image a
    # later candidate build (step 7) leaves behind.
    start_base_app app
    wait_for_healthz 120 || step_fail "step 6: restored app did not become healthy"
    assert_running_app_image "step 6" "$BASE_DIR" "base release"

    login_local_admin "$ADMIN_EMAIL" "$ADMIN_PASSWORD" \
        || step_fail "step 6: local admin sign-in failed after restore"
    if tracks_account_versions; then
        [ "$(session_state "$SCRATCH/http/session-before-backup")" = refused ] \
            || step_fail "step 6: a session from before the backup was not refused after the restore"
        login_local_admin "$ADMIN_EMAIL" "$ADMIN_PASSWORD" "$SCRATCH/http/session-between-restores" \
            || step_fail "step 6: local admin sign-in between the restores failed"
        [ "$(session_state "$SCRATCH/http/session-between-restores")" = accepted ] \
            || step_fail "step 6: the session signed in between the restores does not work"
        step_pass "step 6: the restore advanced every account version and ended the session from before the backup"
    fi
    if issues_api_credentials; then
        [ "$(api_access_state "$SCRATCH/http/api-before-backup")" = refused ] \
            || step_fail "step 6: an API access token from before the backup was not refused after the restore"
        [ "$(api_refresh_state "$SCRATCH/http/api-before-backup")" = refused ] \
            || step_fail "step 6: an API refresh token from before the backup was not refused after the restore"
        issue_working_api_credentials "step 6" "$BASE_DIR" between-restores "between the restores"
        step_pass "step 6: the restore ended the API credentials from before the backup"
    fi

    before="$(count_points "$BASE_DIR" "$POSTRESTORE_DEVICE")"
    ingest_one_point "$INGEST_PASSWORD" "$POSTRESTORE_DEVICE" \
        || step_fail "step 6: authenticated /ingest point was rejected"
    after="$(count_points "$BASE_DIR" "$POSTRESTORE_DEVICE")"
    [ "$after" -eq "$((before + 1))" ] \
        || step_fail "step 6: points count for device '$POSTRESTORE_DEVICE' did not increment ($before -> $after)"

    record_replay_expectation
    capture_manifest "$BASE_DIR" "$SCRATCH/manifest-after-ingest.txt"
    assert_seeded_edits manifest-after-ingest \
        || step_fail "step 6: the seeded edits are not in the trip record before the upgrade"
    step_pass "step 6: restored app healthy, admin sign-in succeeded, ingest accepted a new point ($before -> $after)"
}

# Both image modes take the operator's verified backup before the db image
# changes; the app is already stopped.
backup_before_db_image_change() {
    run_install_script "$BASE_DIR" "$CAND_DIR/scripts/backup_database.sh" --output "$DB_IMAGE_CHANGE_BACKUP_ARCHIVE" \
        || step_fail "step 7: post-ingest backup_database.sh failed before the database image change"
    run_install_script "$BASE_DIR" "$CAND_DIR/scripts/restore_database.sh" --verify-only "$DB_IMAGE_CHANGE_BACKUP_ARCHIVE" \
        || step_fail "step 7: post-ingest restore_database.sh --verify-only rejected the pre-change archive"
}

capture_db_versions() {
    local dir="$1" outfile="$2"
    db_query "$dir" "SELECT version(), postgis_full_version()" > "$outfile" \
        && [ -s "$outfile" ]
}

assert_db_versions_equal() {
    local expected="$1" actual="$2" desc="$3"
    if cmp -s "$expected" "$actual"; then
        step_pass "$desc: version() and postgis_full_version() unchanged ($(cat "$actual"))"
        return 0
    fi
    echo "expected: $(cat "$expected")" >&2
    echo "actual:   $(cat "$actual")" >&2
    step_fail "$desc: version() or postgis_full_version() changed"
}

step7_database_image_migration() {
    local base_image candidate_image
    compose_base stop app
    backup_before_db_image_change
    step_pass "step 7: post-ingest backup produced and verified before replacing the task-owned db volume"

    compose_base down
    remove_stamp_volumes
    compose_cand up -d db \
        || step_fail "step 7: candidate-image db failed to start on the fresh volume"
    wait_for_pg_ready "$CAND_DIR" 180 || step_fail "step 7: candidate-image db did not become ready on a fresh volume"
    capture_db_image_identity "$CAND_DIR" "$SCRATCH/candidate-db-after-migration.txt" \
        || step_fail "step 7: could not capture candidate db image identity"
    base_image="$(db_image_identity_value "$SCRATCH/base-db-before-image-change.txt")"
    candidate_image="$(db_image_identity_value "$SCRATCH/candidate-db-after-migration.txt")"
    [ -n "$base_image" ] || step_fail "step 7: original base db image identity is empty"
    [ -n "$candidate_image" ] || step_fail "step 7: candidate db image identity is empty"
    [ "$base_image" != "$candidate_image" ] \
        || step_fail "step 7: candidate db container is still using the original image identity"
    step_pass "step 7: candidate db image identity differs from the original base image ($base_image -> $candidate_image)"

    prepare_app_image "step 7" "$CAND_DIR" candidate
    run_install_script "$CAND_DIR" "$CAND_DIR/scripts/restore_database.sh" "$DB_IMAGE_CHANGE_BACKUP_ARCHIVE" \
        || step_fail "step 7: candidate restore_database.sh failed on the fresh candidate-image volume"
    capture_manifest "$CAND_DIR" "$SCRATCH/manifest-after-database-image-restore.txt"
    assert_data_manifests_equal "$SCRATCH/manifest-after-ingest.txt" \
        "$SCRATCH/manifest-after-database-image-restore.txt" \
        "step 7a: candidate image fresh-volume restore preserved the post-ingest data"
    assert_restored_account_versions "step 7" "$CAND_DIR" image-migration first-restore
}

# Compose down keeps named volumes, and both checkouts share the pinned
# project name, so the candidate db attaches to the base db's own volume.
step7_database_image_swap() {
    local base_image candidate_image
    compose_base stop app
    backup_before_db_image_change
    step_pass "step 7: post-ingest backup produced and verified before the same-volume db image swap"
    capture_db_versions "$BASE_DIR" "$SCRATCH/db-versions-before-swap.txt" \
        || step_fail "step 7: could not read the base db versions before the swap"
    capture_manifest "$BASE_DIR" "$SCRATCH/manifest-before-swap.txt"

    compose_base down
    compose_cand up -d db \
        || step_fail "step 7: candidate-image db failed to start on the existing volume"
    wait_for_pg_ready "$CAND_DIR" 180 || step_fail "step 7: candidate-image db did not become ready on the existing volume"
    capture_db_image_identity "$CAND_DIR" "$SCRATCH/candidate-db-after-swap.txt" \
        || step_fail "step 7: could not capture candidate db image identity"
    base_image="$(db_image_identity_value "$SCRATCH/base-db-before-image-change.txt")"
    candidate_image="$(db_image_identity_value "$SCRATCH/candidate-db-after-swap.txt")"
    [ -n "$base_image" ] || step_fail "step 7: original base db image identity is empty"
    [ -n "$candidate_image" ] || step_fail "step 7: candidate db image identity is empty"
    [ "$base_image" != "$candidate_image" ] \
        || step_fail "step 7: candidate db container is still using the original image identity"
    step_pass "step 7: candidate db runs a different image on the existing volume ($base_image -> $candidate_image)"

    capture_db_versions "$CAND_DIR" "$SCRATCH/db-versions-after-swap.txt" \
        || step_fail "step 7: could not read the candidate db versions after the swap"
    assert_db_versions_equal "$SCRATCH/db-versions-before-swap.txt" \
        "$SCRATCH/db-versions-after-swap.txt" "step 7a: candidate db image on the existing volume"
    capture_manifest "$CAND_DIR" "$SCRATCH/manifest-after-swap.txt"
    assert_manifests_equal "$SCRATCH/manifest-before-swap.txt" "$SCRATCH/manifest-after-swap.txt" \
        "step 7a: candidate db image on the existing volume serves the same data"
}

# Rollback of a swap returns the base image to the same volume, now holding
# the candidate's writes, before the standard rollback restores the backup.
step8_database_image_swap_back() {
    local base_image candidate_image
    compose_cand stop app
    capture_db_versions "$CAND_DIR" "$SCRATCH/db-versions-before-swap-back.txt" \
        || step_fail "step 8: could not read the candidate db versions before swapping back"
    capture_manifest "$CAND_DIR" "$SCRATCH/manifest-before-swap-back.txt"

    compose_cand down
    compose_base up -d db \
        || step_fail "step 8: base-image db failed to start again on the existing volume"
    wait_for_pg_ready "$BASE_DIR" 180 || step_fail "step 8: base-image db did not become ready again on the existing volume"
    capture_db_image_identity "$BASE_DIR" "$SCRATCH/base-db-after-swap-back.txt" \
        || step_fail "step 8: could not capture the base db image identity after swapping back"
    assert_db_image_identity_equal "$SCRATCH/base-db-before-image-change.txt" \
        "$SCRATCH/base-db-after-swap-back.txt" \
        "step 8: db on the existing volume uses the original base image again"
    base_image="$(db_image_identity_value "$SCRATCH/base-db-after-swap-back.txt")"
    candidate_image="$(db_image_identity_value "$SCRATCH/candidate-db-after-swap.txt")"
    [ "$base_image" != "$candidate_image" ] \
        || step_fail "step 8: swapped-back db image identity unexpectedly matches the candidate image"

    capture_db_versions "$BASE_DIR" "$SCRATCH/db-versions-after-swap-back.txt" \
        || step_fail "step 8: could not read the base db versions after swapping back"
    assert_db_versions_equal "$SCRATCH/db-versions-before-swap-back.txt" \
        "$SCRATCH/db-versions-after-swap-back.txt" "step 8: base db image back on the existing volume"
    capture_manifest "$BASE_DIR" "$SCRATCH/manifest-after-swap-back.txt"
    assert_manifests_equal "$SCRATCH/manifest-before-swap-back.txt" "$SCRATCH/manifest-after-swap-back.txt" \
        "step 8: base db image back on the existing volume serves the candidate's data unchanged"
}

# A DETECTOR_VERSION change makes the candidate reprocess every device on
# startup; the manifest is captured only once that has finished.
verify_detector_reprocess() {
    local v="$1" stale from="$BASE_DETECTOR_VERSION" to="$CANDIDATE_DETECTOR_VERSION"
    wait_for_detector_reprocessed "$CAND_DIR" "$to" "$v" 240 \
        || step_fail "step 7a: DETECTOR_VERSION $from -> $to reprocess did not finish on every eligible device within 240 s"
    stale="$(db_query "$CAND_DIR" \
        "SELECT count(*) FROM trips WHERE source = 'detected' AND detector_version <> ${to}")"
    [ "$stale" = "0" ] \
        || step_fail "step 7a: $stale detected trip(s) do not carry DETECTOR_VERSION $to after the reprocess"
    step_pass "step 7a: DETECTOR_VERSION $from -> $to reprocess finished on every eligible device and every detected trip carries version $to"
}

# Image-only mode upgrades an install whose compose.yaml and .env are exactly
# the base's, so prove that just before the candidate app starts.
assert_image_only_install() {
    local file
    for file in compose.yaml .env; do
        cmp -s "$BASE_DIR/$file" "$CAND_DIR/$file" \
            || step_fail "step 7: image-only candidate $file differs from the base install's"
    done
    step_pass "step 7: image-only candidate keeps the base compose.yaml and .env byte-for-byte"
}

# Compares the base's state, right before the upgrade unless another manifest is
# named, with the candidate's, as the listed differences allow. NAME labels the
# candidate's manifest, and COMPARISON is one of the two
# assert_*data_manifests_equal functions.
compare_with_upgraded() {
    local name="$1" comparison="$2" version="$3" desc="$4" from="${5:-manifest-after-ingest}"
    apply_intended_differences "$SCRATCH/$from.txt" "$SCRATCH/$name.txt" "$version" \
        "$SCRATCH/$name-expected.txt" "$SCRATCH/$name-found.txt" \
        || step_fail "${desc%%:*}: could not apply the intended differences"
    "$comparison" "$SCRATCH/$name-expected.txt" "$SCRATCH/$name-found.txt" "$desc"
}

# Keeps the account, device and point count of every device the detector runs
# for, as the base release has them, so that one the candidate leaves out is
# missed. Devices have ids from schema 26 on.
record_replay_expectation() {
    [ "$BASE_SCHEMA_VERSION" -ge 26 ] || return 0
    db_query "$BASE_DIR" "SELECT d.account_id, d.id, count(p.id) AS points_to_replay FROM accounts a JOIN tracking_devices d ON d.account_id = a.id JOIN points p ON p.account_id = d.account_id AND p.tracking_device_id = d.id WHERE a.is_enabled AND d.enabled AND d.revoked_at IS NULL GROUP BY 1, 2 ORDER BY 1, 2" \
        > "$SCRATCH/points-to-replay.txt" || step_fail "step 6: could not record the devices to replay"
    [ -s "$SCRATCH/points-to-replay.txt" ] || step_fail "step 6: no device has points to replay"
}

# Fails unless the replay's own statistics account for every recorded device
# with exactly its points.
assert_replay_covered() {
    [ "$BASE_SCHEMA_VERSION" -ge 26 ] || return 0
    awk '
        FNR == NR { if ($1 == "replayed" && NF >= 4) points[$2 "|" $3] = $4; next }
        {
            split($0, row, "|")
            found = points[row[1] "|" row[2]]
            if (found != row[3]) {
                print "account " row[1] ", device " row[2] ": " row[3] " points before the upgrade, replayed " (found == "" ? "none" : found)
                bad = 1
            }
            rows++
        }
        END { exit bad || !rows }
    ' "$SCRATCH/replay.txt" "$SCRATCH/points-to-replay.txt" >&2
}

# Runs the runner's full reprocess on every enabled device with points, with
# the app stopped, and prints the points its statistics count for each. Fails
# unless the runner counted every point of a device, and unless each device
# named in the arguments was among them.
replay_detector() {
    compose_cand run --rm --no-deps -T app python - "$@" <<'PYEOF'
import asyncio
import sys

from app.account_context import AccountPool, AccountPrincipal, account_id, control_connection
from app.account_work import external_account_work
from app.application_roles import application_role_pools
from app.capacity import AdmissionManager
from app.config import Config
from app.detector.runner import DetectorRunner

async def replay(pool, capacity, cfg):
    async with pool.connection() as conn:
        cur = await conn.execute(
            "SELECT d.id, d.label, count(p.id) FROM tracking_devices d JOIN points p "
            "ON p.account_id = d.account_id AND p.tracking_device_id = d.id "
            "WHERE d.account_id = %s AND d.enabled AND d.revoked_at IS NULL "
            "GROUP BY d.id, d.label ORDER BY d.id", (account_id(conn),))
        devices = await cur.fetchall()
    for device, label, points in devices:
        runner = DetectorRunner(pool, cfg.detector_params, cfg.full_reprocess_warn_points)
        async with capacity.operation("background", principal=pool.principal):
            async with pool.connection() as conn:
                await runner.reprocess_device_in(conn, device)
        stats = runner.last_stats
        if stats is None or stats["points"] != points:
            raise SystemExit(f"device {label}: the detector did not process its {points} points: {stats}")
        print("replayed", pool.principal.account_id, device, stats["points"], label)
        yield label

async def main(wanted):
    cfg = Config.from_env()
    capacity = AdmissionManager(cfg)
    replayed = []
    async with application_role_pools(cfg.database_url) as pools:
        async with control_connection(pools.control) as conn:
            cur = await conn.execute(
                "SELECT id, is_enabled, auth_version FROM accounts WHERE is_enabled ORDER BY id")
            principals = [AccountPrincipal(*row) for row in await cur.fetchall()]
        for principal in principals:
            async with external_account_work(pools.control, principal.account_id):
                replayed += [label async for label in replay(AccountPool(pools.runtime, principal), capacity, cfg)]
    missing = set(wanted) - set(replayed)
    if missing:
        raise SystemExit(f"not replayed: {', '.join(sorted(missing))}")

asyncio.run(main(sys.argv[1:]))
PYEOF
}

# Shows that every deletion, merge and split still holds when the candidate's
# detector works through all points again.
step7_replay() {
    local version="$1"
    compose_cand stop app >/dev/null
    release_detector_lock \
        || step_fail "step 7: the drill's detector lock session did not end"
    replay_detector "${SEEDED_DEVICES[@]}" > "$SCRATCH/replay.txt" \
        || step_fail "step 7: the full reprocess did not cover every seeded device"
    cat "$SCRATCH/replay.txt"
    assert_replay_covered \
        || step_fail "step 7: the full reprocess did not cover every device and point there was before the upgrade"
    capture_manifest "$CAND_DIR" "$SCRATCH/manifest-after-replay.txt"
    compare_with_upgraded manifest-after-replay assert_reprocessed_data_manifests_equal "$version" \
        "step 7a: a full reprocess of every device changed nothing but its own fields (detected trip detector_version and updated_at, stay ids)"
    assert_seeded_edits manifest-after-replay \
        || step_fail "step 7: a seeded edit did not survive the full reprocess"
    compose_cand start app >/dev/null
    wait_for_healthz 120 || step_fail "step 7: candidate app did not come back healthy after the replay"
}

# An upgrade in place keeps the browser and the app signed in. An upgrade to
# another database image is a restore, which signs both out. The access token
# may expire on the way, so the refresh is what counts.
step7_sign_ins() {
    local pair="$SCRATCH/http/api-between-restores"
    if [ "$DATABASE_IMAGE_MODE" = migration ]; then
        assert_sign_ins_refused "step 7" "after the database image migration" before-backup between-restores
        step_pass "step 7: the restore into the new database image ended every earlier sign-in"
        return 0
    fi
    if tracks_account_versions; then
        [ "$(session_state "$SCRATCH/http/session-between-restores")" = accepted ] \
            || step_fail "step 7: the session signed in before the upgrade does not work after it"
        step_pass "step 7: the session signed in before the upgrade still works"
    fi
    if issues_api_credentials; then
        mobile_signin_offered || step_fail "step 7: the candidate does not offer mobile sign-in"
        renew_api_credentials "$pair" \
            || step_fail "step 7: the API credentials issued before the upgrade could not be refreshed after it"
        [ "$(api_grant_id "$pair")" = "$(cat "$pair.grant")" ] \
            || step_fail "step 7: the refreshed API credentials do not read the account under their grant from before the upgrade"
        step_pass "step 7: the API credentials issued before the upgrade refresh and keep their grant"
    fi
}

step7_upgrade() {
    local v expected account_count identity_count lock_key
    case "$DATABASE_IMAGE_MODE" in
        migration) step7_database_image_migration ;;
        swap) step7_database_image_swap ;;
        *)
            compose_base stop app
            remove_stopped_app
            # Some Compose frontends recreate the db container for the other
            # checkout, which has to happen before the lock is taken in it.
            compose_cand up -d db || step_fail "step 7: db did not start for the candidate"
            wait_for_pg_ready "$CAND_DIR" 180 || step_fail "step 7: db did not become ready for the candidate"
            ;;
    esac
    lock_key="$(detector_lock_key_of "$CAND_DIR")" \
        || step_fail "step 7: could not read DETECTOR_ADVISORY_LOCK_KEY from the candidate app/db.py"
    hold_detector_lock "$lock_key" \
        || step_fail "step 7: could not hold the detector lock before the candidate starts"
    if [ "$IMAGE_ONLY" -eq 1 ]; then
        assert_image_only_install
    fi
    start_candidate_app "step 7"
    wait_for_healthz 120 || step_fail "step 7: candidate app did not become healthy"
    assert_running_app_image "step 7" "$CAND_DIR" "candidate"

    expected="$(candidate_versions)" \
        || step_fail "step 7: could not read the migrations the candidate knows"
    assert_ledger_is "step 7" "$CAND_DIR" "$expected" candidate
    v="$(schema_version "$CAND_DIR")"

    capture_manifest "$CAND_DIR" "$SCRATCH/manifest-after-upgrade.txt"
    detector_lock_is_held "$lock_key" \
        || step_fail "step 7: the detector lock was lost before the first comparison"
    compare_with_upgraded manifest-after-upgrade assert_data_manifests_equal "$v" \
        "step 7a: candidate healthy, schema_version=$v, every known migration applied, data unchanged"
    verify_defaulted_additions "$CAND_DIR" "$v"
    step7_replay "$v"
    if [ "$BASE_DETECTOR_VERSION" != "$CANDIDATE_DETECTOR_VERSION" ]; then
        verify_detector_reprocess "$v"
        capture_manifest "$CAND_DIR" "$SCRATCH/manifest-after-reprocess.txt"
        compare_with_upgraded manifest-after-reprocess assert_reprocessed_data_manifests_equal "$v" \
            "step 7a: candidate healthy, schema_version=$v, every known migration applied, data unchanged apart from the reprocess-owned fields (detected trip detector_version and updated_at, stay ids)"
    fi
    step7_sign_ins
    verify_ownership_upgrade "$CAND_DIR" "$v"

    oidc_env_loaded "$CAND_DIR" \
        || step_fail "step 7: candidate app did not receive the preserved OIDC configuration"
    account_count="$(db_query "$CAND_DIR" \
        "SELECT count(*) FROM accounts WHERE email = '${ADMIN_EMAIL}' AND password_hash IS NOT NULL")"
    [ "$account_count" = "1" ] \
        || step_fail "step 7: migrated local administrator account was not present exactly once"
    identity_count="$(db_query "$CAND_DIR" "SELECT count(*) FROM oidc_identities")"
    [ "$identity_count" = "0" ] \
        || step_fail "step 7: migrated local administrator unexpectedly started with a linked OIDC identity"
    if login_page_offers_oidc; then
        step_fail "step 7: configured but unlinked OIDC was incorrectly offered as a sign-in option"
    fi
    login_local_admin "$ADMIN_EMAIL" "$ADMIN_PASSWORD" \
        || step_fail "step 7: migrated original local password did not sign in"
    step_pass "step 7b: original local password works; preserved OIDC configuration remains unavailable until explicitly linked"

    db_query "$CAND_DIR" \
        "INSERT INTO oidc_identities (account_id, issuer, subject, provider_email, provider_display_name) SELECT id, '${OIDC_ISSUER}', '${OIDC_SUBJECT}', '${OIDC_EMAIL}', 'Upgrade drill identity' FROM accounts WHERE email = '${ADMIN_EMAIL}'" \
        >/dev/null
    identity_count="$(db_query "$CAND_DIR" \
        "SELECT count(*) FROM oidc_identities oi JOIN accounts a ON a.id = oi.account_id WHERE a.email = '${ADMIN_EMAIL}' AND oi.issuer = '${OIDC_ISSUER}' AND oi.subject = '${OIDC_SUBJECT}'")"
    [ "$identity_count" = "1" ] \
        || step_fail "step 7: explicit candidate-schema OIDC identity link was not stored exactly once"
    login_page_offers_oidc \
        || step_fail "step 7: stored OIDC identity was not offered as a candidate sign-in option"
    step_pass "step 7c: representative OIDC identity linked through the candidate schema and offered for sign-in; no external provider contacted"

    ROTATED_PASSWORD="$(python3 -c 'import secrets; print(secrets.token_urlsafe(18))')"
    rotate_candidate_password \
        || step_fail "step 7: supported account recovery command did not rotate the local password"
    login_local_admin "$ADMIN_EMAIL" "$ROTATED_PASSWORD" \
        || step_fail "step 7: rotated local password did not sign in"
    if login_local_admin "$ADMIN_EMAIL" "$ADMIN_PASSWORD"; then
        step_fail "step 7: original local password still signed in after rotation"
    fi
    step_pass "step 7d: supported account recovery command rotated the password; the new password works and the original fails"
    issue_sign_ins "step 7" "$CAND_DIR" after-upgrade "$ROTATED_PASSWORD"
}

step8_rollback() {
    local expected has_accounts oidc_relation local_admin_relation local_admin_count
    local base_image candidate_image
    if [ "$DATABASE_IMAGE_MODE" = swap ]; then
        step8_database_image_swap_back
    fi
    compose_base down
    remove_stamp_volumes
    compose_base up -d db
    # Same fresh-volume PostGIS init time as step 5's wait_for_pg_ready call.
    wait_for_pg_ready "$BASE_DIR" 180 || step_fail "step 8: fresh db did not become ready"
    if [ -n "$DATABASE_IMAGE_MODE" ]; then
        capture_db_image_identity "$BASE_DIR" "$SCRATCH/base-db-after-rollback.txt" \
            || step_fail "step 8: could not capture the restored base db image identity"
        assert_db_image_identity_equal "$SCRATCH/base-db-before-image-change.txt" \
            "$SCRATCH/base-db-after-rollback.txt" \
            "step 8: fresh rollback db uses the original base image"
        base_image="$(db_image_identity_value "$SCRATCH/base-db-after-rollback.txt")"
        candidate_image="$(db_image_identity_value "$SCRATCH/candidate-db-after-${DATABASE_IMAGE_MODE}.txt")"
        [ "$base_image" != "$candidate_image" ] \
            || step_fail "step 8: rollback db image identity unexpectedly matches the candidate image"
    fi
    prepare_app_image "step 8" "$BASE_DIR" "base release"
    run_install_script "$BASE_DIR" "$CAND_DIR/scripts/restore_database.sh" "$BACKUP_ARCHIVE" \
        || step_fail "step 8: restore_database.sh failed restoring the pre-upgrade archive"
    assert_restored_account_versions "step 8" "$BASE_DIR" second-restore first-restore

    start_base_app app
    wait_for_healthz 120 || step_fail "step 8: rolled-back base app did not become healthy"
    assert_running_app_image "step 8" "$BASE_DIR" "base release"
    assert_sign_ins_refused "step 8" "after the second restore" before-backup between-restores after-upgrade
    if tracks_account_versions; then
        step_pass "step 8: the second restore gave every account another version and ended every earlier session"
    fi
    if issues_api_credentials; then
        step_pass "step 8: the second restore ended all earlier API credentials"
    fi

    expected="$(tree_versions "$BASE_DIR")" \
        || step_fail "step 8: could not read the base release's migrations"
    assert_ledger_is "step 8" "$BASE_DIR" "$expected" "base release"

    print_detector_watermark "$BASE_DIR" "step 8a"
    capture_manifest "$BASE_DIR" "$SCRATCH/manifest-after-rollback.txt"
    # Compared against the PRE-ingest baseline, not manifest-after-ingest:
    # the archive being restored here predates step 6's post-restore ingest
    # point, so a correct rollback must show that write as lost, exactly as
    # the documented rollback contract promises.
    assert_manifests_equal "$SCRATCH/manifest-before.txt" "$SCRATCH/manifest-after-rollback.txt" \
        "step 8a: rollback restored the prior release + pre-upgrade data; the post-backup ingest write was lost as documented"

    login_local_admin "$ADMIN_EMAIL" "$ADMIN_PASSWORD" \
        || step_fail "step 8: original local password did not work after rollback"
    if login_local_admin "$ADMIN_EMAIL" "$ROTATED_PASSWORD"; then
        step_fail "step 8: candidate-rotated password incorrectly worked after rollback"
    fi
    has_accounts="$(db_query "$BASE_DIR" "SELECT to_regclass('accounts') IS NOT NULL")"
    if [ "$has_accounts" = "t" ]; then
        oidc_relation="$(db_query "$BASE_DIR" "SELECT to_regclass('oidc_identities') IS NOT NULL")"
        [ "$oidc_relation" = "t" ] \
            || step_fail "step 8: restored modern auth schema is missing the oidc_identities relation"
        local_admin_relation="$(db_query "$BASE_DIR" "SELECT to_regclass('local_admin') IS NULL")"
        [ "$local_admin_relation" = "t" ] \
            || step_fail "step 8: restored modern auth schema unexpectedly retained the local_admin relation"
        if login_page_offers_oidc; then
            step_fail "step 8: rolled-back modern login offered OIDC without a linked identity"
        fi
        step_pass "step 8b: modern accounts schema and local password restored; rotated password and candidate-only OIDC state absent"
    else
        [ "$(db_query "$BASE_DIR" "SELECT to_regclass('accounts') IS NULL")" = "t" ] \
            || step_fail "step 8: candidate-only accounts relation survived rollback"
        [ "$(db_query "$BASE_DIR" "SELECT to_regclass('oidc_identities') IS NULL")" = "t" ] \
            || step_fail "step 8: candidate-only OIDC identity state survived rollback"
        login_page_offers_oidc \
            || step_fail "step 8: rolled-back legacy login did not offer OIDC from the preserved configuration"
        local_admin_count="$(db_query "$BASE_DIR" \
            "SELECT count(*) FROM local_admin WHERE id = 1 AND email = '${ADMIN_EMAIL}' AND password_hash IS NOT NULL")"
        [ "$local_admin_count" = "1" ] \
            || step_fail "step 8: legacy local_admin state was not restored exactly once"
        step_pass "step 8b: original password and legacy OIDC login restored; rotated password and candidate-only auth state absent"
    fi
    assert_ingest_accepted "step 8" "$BASE_DIR"
    issue_sign_ins "step 8" "$BASE_DIR" after-rollback "$ADMIN_PASSWORD"
}

# Moving to the candidate by restore instead of in place: a new install, with
# the same .env, loads the archive the base release's own script made.
step9_restore_into_candidate() {
    local expected v lock_key
    compose_base down
    remove_stopped_app
    remove_stamp_volumes
    compose_cand up -d db || step_fail "step 9: db did not start for the fresh candidate install"
    wait_for_pg_ready "$CAND_DIR" 180 || step_fail "step 9: fresh candidate db did not become ready"
    prepare_app_image "step 9" "$CAND_DIR" candidate
    run_install_script "$CAND_DIR" "$CAND_DIR/scripts/restore_database.sh" "$BASE_RELEASE_ARCHIVE" \
        || step_fail "step 9: restore_database.sh failed restoring the base release's own archive"
    assert_restored_account_versions "step 9" "$CAND_DIR" candidate-restore first-restore second-restore

    # As in step 7: no background pass may change a trip before the comparison.
    lock_key="$(detector_lock_key_of "$CAND_DIR")" \
        || step_fail "step 9: could not read DETECTOR_ADVISORY_LOCK_KEY from the candidate app/db.py"
    hold_detector_lock "$lock_key" \
        || step_fail "step 9: could not hold the detector lock before the candidate starts"
    start_candidate_app "step 9"
    wait_for_healthz 120 || step_fail "step 9: candidate app did not become healthy on the restored archive"
    assert_running_app_image "step 9" "$CAND_DIR" "candidate"
    expected="$(candidate_versions)" \
        || step_fail "step 9: could not read the migrations the candidate knows"
    assert_ledger_is "step 9" "$CAND_DIR" "$expected" candidate
    v="$(schema_version "$CAND_DIR")"
    capture_manifest "$CAND_DIR" "$SCRATCH/manifest-restored-into-candidate.txt"
    detector_lock_is_held "$lock_key" \
        || step_fail "step 9: the detector lock was lost before the comparison"
    compare_with_upgraded manifest-restored-into-candidate assert_data_manifests_equal "$v" \
        "step 9: the base release's own archive restored into a fresh candidate install matches the data before that backup" \
        manifest-before
    verify_defaulted_additions "$CAND_DIR" "$v" "step 9"
    assert_seeded_edits manifest-restored-into-candidate \
        || step_fail "step 9: a seeded edit did not survive the restore into the candidate"
    release_detector_lock \
        || step_fail "step 9: the drill's detector lock session did not end"

    assert_sign_ins_refused "step 9" "after the restore into the candidate" \
        before-backup between-restores after-upgrade after-rollback
    login_local_admin "$ADMIN_EMAIL" "$ADMIN_PASSWORD" \
        || step_fail "step 9: the archived local password did not sign in"
    assert_ingest_accepted "step 9" "$CAND_DIR"
    step_pass "step 9: every earlier sign-in is refused, while the archived password and tracker login work"
}

# --- run the drill -------------------------------------------------------

step_materialize
step1_base_up
step2_seed
step3_manifest_before
step4_backup_and_verify
step5_destroy_and_restore
step6_post_restore_check
step7_upgrade
step8_rollback
step9_restore_into_candidate

echo
echo "==== upgrade_check.sh: all drill steps passed ===="
echo "base:      $BASE_REF"
echo "candidate: $CANDIDATE_REF"
if [ -n "$CANDIDATE_IMAGE" ]; then
    echo "candidate image: $CANDIDATE_IMAGE"
fi
if [ -n "$DATABASE_IMAGE_MODE" ]; then
    echo "db image mode: $DATABASE_IMAGE_MODE"
fi
if [ "$IMAGE_ONLY" -eq 1 ]; then
    echo "mode:      image-only (base compose.yaml and .env)"
fi
echo "project:   $PROJECT"
