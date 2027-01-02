#!/usr/bin/env bash
# Restores a scripts/backup_database.sh archive into a fresh "mileage"
# database, or inspects an archive offline without touching a database.
# Run from the directory containing compose.yaml. The db service must
# already be running (it supplies the pinned pg_restore/psql build); a
# full restore additionally refuses to run while the app service is up,
# and refuses any target database that already holds application data. It
# also refuses an archive the app image does not support, before changing
# anything.
# After the load it signs every account out by moving its auth_version past
# any value a session could hold.
#
# Usage:
#   scripts/restore_database.sh [--skip-checksum] ARCHIVE
#   scripts/restore_database.sh --verify-only ARCHIVE
#
# --skip-checksum skips only the checksum check (archive-structure
# validation always runs), for an operator who separately verified a
# relocated archive's integrity. Not valid together with --verify-only.
#
# Env vars:
#   COMPOSE_CMD   override compose command autodetection, e.g. "podman-compose"
set -euo pipefail

usage() {
    cat >&2 <<'EOF'
usage: scripts/restore_database.sh [--skip-checksum] ARCHIVE
       scripts/restore_database.sh --verify-only ARCHIVE

Restores ARCHIVE (a scripts/backup_database.sh custom-format dump) into a
fresh "mileage" database on the running db service, or with --verify-only
checks the archive's checksum and structure and prints its schema version,
without connecting to or changing a database. Both modes require the db service already running.
A full restore additionally refuses to run while the app service is up.
EOF
    exit "${1:-1}"
}

SKIP_CHECKSUM=0
VERIFY_ONLY=0
POSITIONAL=()
while [ "$#" -gt 0 ]; do
    case "$1" in
        --skip-checksum) SKIP_CHECKSUM=1; shift ;;
        --verify-only) VERIFY_ONLY=1; shift ;;
        -h|--help) usage 0 ;;
        --) shift
            while [ "$#" -gt 0 ]; do POSITIONAL+=("$1"); shift; done
            ;;
        -*) echo "error: unrecognized argument: $1" >&2; usage ;;
        *) POSITIONAL+=("$1"); shift ;;
    esac
done

if [ "${#POSITIONAL[@]}" -ne 1 ]; then
    echo "error: expected exactly one ARCHIVE argument, got ${#POSITIONAL[@]}." >&2
    usage
fi
ARCHIVE="${POSITIONAL[0]}"

if [ "$VERIFY_ONLY" -eq 1 ] && [ "$SKIP_CHECKSUM" -eq 1 ]; then
    echo "error: --skip-checksum is not valid with --verify-only." >&2
    usage
fi

if [ ! -f compose.yaml ]; then
    echo "error: compose.yaml not found in the current directory; run this script from the canonical installation checkout." >&2
    exit 1
fi

if [ ! -f "$ARCHIVE" ]; then
    echo "error: archive not found: $ARCHIVE" >&2
    exit 1
fi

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

# The sidecar records only the archive's basename, so verification has to
# run from the archive's own directory to resolve that name.
verify_checksum() {
    local archive="$1" archive_dir archive_base sidecar_base
    archive_dir="$(dirname -- "$archive")"
    archive_base="$(basename -- "$archive")"
    sidecar_base="${archive_base}.sha256"
    if [ ! -f "${archive_dir}/${sidecar_base}" ]; then
        echo "error: checksum sidecar not found: ${archive_dir}/${sidecar_base}" >&2
        exit 1
    fi
    if command -v sha256sum >/dev/null 2>&1; then
        if ! (cd "$archive_dir" && sha256sum -c "$sidecar_base") > /dev/null; then
            echo "error: checksum verification failed for $archive" >&2
            exit 1
        fi
    elif command -v shasum >/dev/null 2>&1; then
        if ! (cd "$archive_dir" && shasum -a 256 -c "$sidecar_base") > /dev/null; then
            echo "error: checksum verification failed for $archive" >&2
            exit 1
        fi
    else
        echo "error: neither sha256sum nor shasum found on PATH." >&2
        exit 1
    fi
}

# The container prints this only after pg_restore succeeded, so output that was
# cut off on its way here cannot pass for a complete answer. It reads the rest
# of the archive first: Podman can drop the output of a command that ends
# with input left, and still report success.
COMPLETE_MARKER="; odograph-output-complete"
# The same number as in app/db.py.
FIRST_2_0_MIGRATION=100

read_toc() {
    local output
    # shellcheck disable=SC2016 # Expanded by the container's shell.
    output="$($compose_cmd exec -T db sh -c 'pg_restore --list && cat > /dev/null && echo "$1"' sh "$COMPLETE_MARKER" < "$ARCHIVE")" || return 1
    awk -v marker="$COMPLETE_MARKER" '
        $0 == marker { complete = 1; next }
        { print }
        END { exit !complete }
    ' <<< "$output"
}

# Reads the contents once into words such as "schema:tiger ". A failed read must
# not look like a missing entry, which would skip a check that depends on it.
# "role-setup" stands for what only the role setup leaves on a public table: a
# policy, or a managed role as its owner.
read_toc_entries() {
    toc_entries="$(awk '
        $4 == "EXTENSION" { printf "extension:%s ", $6 }
        $4 == "SCHEMA" { printf "schema:%s ", $6 }
        $4 == "TABLE" && $5 == "public" {
            printf "table:%s ", $6
            if ($NF ~ /^odograph_(migrate|bootstrap|control|runtime)$/) roles = 1
        }
        $4 == "TABLE" && $5 == "odograph_service" { printf "table:odograph_service.%s ", $6 }
        $4 == "POLICY" && $5 == "public" { roles = 1 }
        END { if (roles) printf "role-setup "; print "end" }
    ' <<< "$toc")" || toc_entries=""
    case "$toc_entries" in
        *end) ;;
        *)
            echo "error: could not read the archive's table of contents; nothing was changed." >&2
            exit 1
            ;;
    esac
}

toc_has() {
    case " $toc_entries" in
        *" $1 "*) return 0 ;;
        *) return 1 ;;
    esac
}

# Prints the highest version in the archive's own migration ledger, 0 for an
# empty one, then every version. Fails on anything but one complete table of
# whole numbers.
read_archive_ledger() {
    local output
    # shellcheck disable=SC2016 # Expanded by the container's shell.
    output="$($compose_cmd exec -T db sh -c 'pg_restore --file=- --data-only --schema=public --table=schema_migrations && cat > /dev/null && echo "$1"' sh "$COMPLETE_MARKER" < "$ARCHIVE")" || return 1
    awk -F '\t' -v marker="$COMPLETE_MARKER" '
        $0 == marker { complete = 1; next }
        !copying && /^COPY public\.schema_migrations \(.*\) FROM stdin;$/ {
            copying = 1
            tables++
            header = $0
            sub(/^[^(]*\(/, "", header)
            sub(/\).*$/, "", header)
            count = split(header, columns, /, */)
            for (i = 1; i <= count; i++) if (columns[i] == "version") column = i
            next
        }
        copying && $0 == "\\." { copying = 0; ended = 1; next }
        copying {
            if (!column || $column !~ /^[0-9]+$/ || length($column) > 9) bad = 1
            else {
                versions = versions " " ($column + 0)
                if ($column + 0 > newest) newest = $column + 0
            }
        }
        END {
            if (!complete || tables != 1 || !ended || !column || bad) exit 1
            print (newest + 0) versions
        }
    ' <<< "$output"
}

# Sets archive_version, empty when the archive has no migration ledger, and
# archive_versions, every version in it.
load_archive_version() {
    local ledger
    archive_version=""
    archive_versions=""
    toc_has table:schema_migrations || return 0
    if ! ledger="$(read_archive_ledger)"; then
        echo "error: could not read the schema version from $ARCHIVE; nothing was changed. The archive may be damaged." >&2
        exit 1
    fi
    archive_version="${ledger%% *}"
    archive_versions="${ledger#"$archive_version"}"
}

if [ "$VERIFY_ONLY" -eq 1 ]; then
    verify_checksum "$ARCHIVE"
    echo "Checksum OK: $ARCHIVE matches its .sha256 sidecar."

    # No -d/--dbname anywhere here: --verify-only must never connect to or
    # change a database, only read the archive's own table of contents.
    toc="$(read_toc)" || {
        echo "error: pg_restore --list failed. Either the archive is corrupt / not a compatible custom-format dump, or the db service is not running (start it with: $compose_cmd up -d db)." >&2
        exit 1
    }
    member_count="$(printf '%s\n' "$toc" | wc -l | tr -d '[:space:]')"
    echo "Archive structure OK: $member_count line(s) in the table of contents."
    read_toc_entries
    load_archive_version
    echo "Archive schema version: ${archive_version:-none, it predates any migration}"
    exit 0
fi

# --- Full restore below. Every precondition is checked before anything
# that could modify the target database. ---

# No -h here would probe the unix socket, which even the postgres
# entrypoint's temporary init-phase server (fresh volume only, before
# initdb/PostGIS setup finishes and the real server starts) listens on --
# a "ready" from that server can be followed by "connection refused" once
# it stops. The init-phase server never listens on TCP, so probing
# 127.0.0.1 only succeeds once the final server is accepting connections.
db_ready=0
for _ in 1 2 3 4 5 6 7 8 9 10; do
    if $compose_cmd exec -T db pg_isready -h 127.0.0.1 -p 5432 -U mileage -d mileage > /dev/null 2>&1; then
        db_ready=1
        break
    fi
    sleep 1
done
if [ "$db_ready" -ne 1 ]; then
    echo "error: db service did not answer pg_isready. Start it first (e.g. $compose_cmd up -d db) and wait for it to become healthy." >&2
    exit 1
fi

app_state="stopped"
compose_words=()
read -r -a compose_words <<< "$compose_cmd"
compose_program="${compose_words[0]:-}"
compose_program_name="$(basename -- "$compose_program")"

classify_app_container_state() {
    case "$1" in
        running) app_state="running" ;;
        exited|created|configured|stopped) ;;
        *) app_state="unknown" ;;
    esac
}

case "$compose_program_name" in
    podman-compose)
        # podman-compose ps has no service filter. Its format option is passed
        # to podman ps, so request service labels and container state as fields.
        # podman-compose before 1.5.0 sets only the docker service label, so
        # read both and resolve them here, where a disagreement fails closed.
        if ! app_listing="$($compose_cmd ps --format '{{.Names}}|{{.State}}|{{.Label "io.podman.compose.service"}}|{{.Label "com.docker.compose.service"}}' 2>/dev/null)"; then
            echo "error: unable to determine whether the app service is stopped; podman-compose ps failed." >&2
            exit 1
        fi
        if [ -n "$app_listing" ]; then
            database_service_present=0
            while IFS= read -r app_row; do
                case "$app_row" in
                    *'|'*'|'*'|'*'|'*) app_state="unknown"; break ;;
                    *'|'*'|'*'|'*) ;;
                    *) app_state="unknown"; break ;;
                esac
                IFS='|' read -r container_name container_state podman_service docker_service <<< "$app_row"
                if [ -n "$podman_service" ] && [ -n "$docker_service" ] && [ "$podman_service" != "$docker_service" ]; then
                    app_state="unknown"; break
                fi
                container_service="${podman_service:-$docker_service}"
                case "$container_name" in
                    ""|*[![:alnum:]_.-]*) app_state="unknown"; break ;;
                esac
                case "$container_state" in
                    ""|*[![:alpha:]_-]*) app_state="unknown"; break ;;
                esac
                case "$container_state" in
                    running|exited|created|configured|stopped|paused|restarting|removing|dead) ;;
                    *) app_state="unknown"; break ;;
                esac
                case "$container_service" in
                    ""|*[![:alnum:]_.-]*) app_state="unknown"; break ;;
                esac
                if [ "$container_service" = "db" ]; then
                    database_service_present=1
                elif [ "$container_service" = "app" ]; then
                    classify_app_container_state "$container_state"
                    if [ "$app_state" = "running" ] || [ "$app_state" = "unknown" ]; then
                        break
                    fi
                fi
            done <<< "$app_listing"
            if [ "$app_state" != "unknown" ] && [ "$database_service_present" -ne 1 ]; then
                app_state="unknown"
            fi
        else
            app_state="unknown"
        fi
        ;;
    docker)
        if [ "${compose_words[1]:-}" != "compose" ]; then
            echo "error: unsupported Compose command; use docker compose or podman-compose for a full restore." >&2
            exit 1
        fi
        if ! compose_services="$($compose_cmd config --services 2>/dev/null)"; then
            echo "error: unable to determine whether the app service is stopped; docker compose config failed." >&2
            exit 1
        fi
        if [ -z "$compose_services" ]; then
            app_state="unknown"
        else
            app_service_present=0
            database_service_present=0
            while IFS= read -r service_name; do
                case "$service_name" in
                    ""|*[![:alnum:]_.-]*) app_state="unknown"; break ;;
                    app) app_service_present=1 ;;
                    db) database_service_present=1 ;;
                esac
            done <<< "$compose_services"
            if [ "$database_service_present" -ne 1 ]; then
                app_state="unknown"
            elif [ "$app_service_present" -eq 1 ]; then
                if ! app_ids="$($compose_cmd ps --all --quiet app 2>/dev/null)"; then
                    echo "error: unable to determine whether the app service is stopped; docker compose ps failed." >&2
                    exit 1
                fi
                if [ -n "$app_ids" ]; then
                    while IFS= read -r app_id; do
                        if [[ ! "$app_id" =~ ^[[:xdigit:]]{12,64}$ ]]; then
                            app_state="unknown"
                            break
                        fi
                        if ! container_state="$("$compose_program" inspect --format '{{.State.Status}}' "$app_id" 2>/dev/null)"; then
                            app_state="unknown"
                            break
                        fi
                        classify_app_container_state "$container_state"
                        if [ "$app_state" = "running" ] || [ "$app_state" = "unknown" ]; then
                            break
                        fi
                    done <<< "$app_ids"
                fi
            fi
        fi
        ;;
    *)
        echo "error: unsupported Compose command; use docker compose or podman-compose for a full restore." >&2
        exit 1
        ;;
esac

if [ "$app_state" = "running" ]; then
    echo "error: the app service appears to be running. Stop it first (e.g. $compose_cmd stop app) -- a live app must not race the restore." >&2
    exit 1
fi
if [ "$app_state" = "unknown" ]; then
    echo "error: unable to determine whether the app service is stopped from Compose's structured container state; refusing restore." >&2
    exit 1
fi

# A fresh postgis-image database already owns extension relations such as
# spatial_ref_sys, so this excludes anything pg_depend marks as
# extension-owned (deptype 'e'); everything else, including
# schema_migrations, means the target already has application data.
# The answer is always a word, so a lost one is never read as "empty".
EMPTY_TARGET_SQL="SELECT COALESCE('found: ' || string_agg(t.relname::text, ' '), 'empty') FROM (SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname NOT IN ('pg_catalog','information_schema') AND c.relkind IN ('r','p','v','m','S','f') AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.classid = 'pg_class'::regclass AND d.objid = c.oid AND d.deptype = 'e') LIMIT 5) t;"
target_state() {
    $compose_cmd exec -T db psql -X -U mileage -d mileage -Atc "$EMPTY_TARGET_SQL"
}
target="$(target_state)" || target=""
case "$target" in
    empty) ;;
    "found: "*)
        echo "error: the mileage database is not empty; refusing to restore over existing data. Found relation(s): ${target#found: }" >&2
        echo "Restore into a fresh database volume/Compose project instead." >&2
        exit 1
        ;;
    *)
        echo "error: could not tell whether the mileage database is empty; refusing to restore." >&2
        exit 1
        ;;
esac

# Device, inode, size and modification time of the file ARCHIVE resolves to,
# with GNU stat, else BSD stat. Fails rather than guess. This notices a backup
# job that rewrites the file during a restore, not a deliberate swap.
archive_identity() {
    local path="$ARCHIVE" identity
    case "$path" in /*) ;; *) path="./$path" ;; esac
    identity="$(stat -L -c '%d:%i:%s:%y' "$path" 2>/dev/null)" \
        || identity="$(stat -L -f '%d:%i:%z:%Fm' "$path" 2>/dev/null)" || return 1
    [[ "$identity" =~ ^[0-9]+:[0-9]+:[0-9]+:-?[0-9][0-9:.\ +-]*$ ]] || return 1
    printf '%s\n' "$identity"
}

if ! archive_seen="$(archive_identity)"; then
    echo "error: could not read the file details of $ARCHIVE, so a change during the restore would go unnoticed; nothing was changed." >&2
    exit 1
fi

archive_unchanged() {
    local now
    now="$(archive_identity)" && [ "$now" = "$archive_seen" ]
}

if [ "$SKIP_CHECKSUM" -eq 1 ]; then
    echo "WARNING: --skip-checksum given; skipping checksum verification. Proceeding only because you have separately verified this archive's integrity." >&2
else
    verify_checksum "$ARCHIVE"
    echo "Checksum OK: $ARCHIVE matches its .sha256 sidecar."
fi

restore_tmp=""
load_pid=""
load_result=""
stage="checking"
load_name="odograph-restore-$$-$RANDOM"

cleanup_restore_tmp() {
    local exit_code=$?
    trap - EXIT HUP INT TERM
    if [ -n "$restore_tmp" ]; then
        rm -R -f -- "$restore_tmp" || true
    fi
    exit "$exit_code"
}

report_unfinished_restore() {
    echo "error: data restored, but restricted-role reconstruction, migrations, security validation or signing out old sessions failed or did not finish. Keep the app stopped; restore into a fresh database with the matching application image." >&2
}

# The load runs in its own process group, so this also stops the runtime
# client that podman-compose starts.
stop_load() {
    local _ pid
    # The load is the only background job, so $! covers a signal that arrives
    # before load_pid is set.
    pid="${load_pid:-${!:-}}"
    [ -n "$pid" ] || return 0
    kill -TERM -- "-$pid" 2>/dev/null || return 0
    for _ in 1 2 3 4 5; do
        kill -0 -- "-$pid" 2>/dev/null || return 0
        sleep 1
    done
    kill -KILL -- "-$pid" 2>/dev/null || true
    wait "$pid" 2>/dev/null || true
}

# pg_restore's own exit status, printed by the container once it has exited.
read_load_result() {
    awk '$1 == "odograph-restore-exit" && NF == 2 && $2 ~ /^[0-9]+$/ { result = $2 } END { print result }' "$load_output"
}

# pg_restore has exited, but the server may still be ending its session, and
# until then the load could still commit.
load_session_ended() {
    local answer _
    for _ in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20 21 22 23 24 25 26 27 28 29 30; do
        answer="$($compose_cmd exec -T db psql -X -U mileage -d mileage -Atc \
            "SELECT CASE WHEN EXISTS (SELECT 1 FROM pg_stat_activity WHERE application_name = '$load_name') THEN 'open' ELSE 'ended' END;")" || answer=""
        [ "$answer" != "ended" ] || return 0
        sleep 1
    done
    return 1
}

# Says that nothing was restored only when that has been checked. The load is one
# transaction, so a missing table proves the rollback if the archive has tables.
report_failed_load() {
    # Anything else the Compose frontend printed may explain the failure.
    awk '$1 != "odograph-restore-exit"' "$load_output" >&2 || true
    if [ -n "$load_result" ] && [ "$load_result" != "0" ] && [[ " $toc_entries" == *" table:"* ]] && load_session_ended && [ "$(target_state)" = "empty" ]; then
        echo "error: the restore failed and nothing was restored. Fix the problem shown above, then run the same command again." >&2
        return
    fi
    echo "error: the restore did not finish and its result is unclear. Keep the app stopped." >&2
    echo "Restart the database ($compose_cmd restart db), which ends any leftover load, then run the same command again." >&2
    echo "If it then refuses because the database is not empty, restore into a new Compose project." >&2
}

# 1,000,000,000 moves past any version an account could have reached since the
# backup. The random part, below 2^48, makes two restores of one archive differ,
# so a session from one does not work after the other.
draw_version_step() {
    local byte bytes=() drawn step=0
    drawn="$(od -An -N6 -tu1 /dev/urandom)" || return 1
    read -r -a bytes <<< "$drawn" || return 1
    [ "${#bytes[@]}" -eq 6 ] || return 1
    for byte in "${bytes[@]}"; do
        [[ "$byte" =~ ^[0-9]{1,3}$ ]] && [ "$((10#$byte))" -le 255 ] || return 1
        step=$((step * 256 + 10#$byte))
    done
    echo "$((step + 1000000000))"
}

# Signs every account out here rather than in the app image, since the image
# may be an older release, and an archive from before the service schema never
# reaches the image's own step. The answer proves the statement finished.
sign_out_restored_accounts() {
    local step answer
    if ! step="$(draw_version_step)"; then
        echo "error: could not read random bytes from the system." >&2
        return 1
    fi
    answer="$($compose_cmd exec -T db psql -X -q -v ON_ERROR_STOP=1 -U mileage -d mileage -Atc \
        "DO \$\$ BEGIN IF EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid = to_regclass('public.accounts') AND attname = 'auth_version' AND NOT attisdropped) THEN UPDATE public.accounts SET auth_version = auth_version + $step; END IF; END \$\$; SELECT 'odograph-signed-out';")" || return 1
    [[ $'\n'"$answer"$'\n' == *$'\nodograph-signed-out\n'* ]]
}

on_signal() {
    # A second signal stops the script without waiting for these checks.
    trap - HUP INT TERM
    case "$stage" in
        loading)
            stop_load
            load_result="$(read_load_result)" || load_result=""
            report_failed_load
            ;;
        loaded) report_unfinished_restore ;;
    esac
    exit "$1"
}

trap cleanup_restore_tmp EXIT
trap 'on_signal 129' HUP
trap 'on_signal 130' INT
trap 'on_signal 143' TERM

umask 077
restore_tmp="$(mktemp -d "${TMPDIR:-/tmp}/odograph-restore.XXXXXX")"
load_output="$restore_tmp/load.out"
: > "$load_output"

if ! toc="$(read_toc)"; then
    echo "error: pg_restore --list failed against $ARCHIVE; archive appears corrupt or is not a compatible custom-format dump." >&2
    exit 1
fi
echo "Archive structure OK."
read_toc_entries

bootstrap_sql=""
if toc_has extension:postgis_tiger_geocoder; then
    toc_has schema:tiger || bootstrap_sql+=$'CREATE SCHEMA IF NOT EXISTS tiger;\n'
    toc_has schema:tiger_data || bootstrap_sql+=$'CREATE SCHEMA IF NOT EXISTS tiger_data;\n'
fi
if toc_has extension:postgis_topology && ! toc_has schema:topology; then
    bootstrap_sql+=$'CREATE SCHEMA IF NOT EXISTS topology;\n'
fi

# Only marked output counts, since a Compose frontend may add lines of its own.
read_image_version() {
    local output
    output="$($compose_cmd run --rm --no-deps -T app python -c 'from app.db import MIGRATIONS_DIR; print("odograph-newest-migration", max(int(p.name.split("_", 1)[0]) for p in MIGRATIONS_DIR.glob("*.sql")))')" || return 1
    awk '
        $1 == "odograph-newest-migration" { answers++; version = $2; if (NF != 2 || $2 !~ /^[0-9]+$/) bad = 1 }
        END { if (answers != 1 || bad) exit 1; print version }
    ' <<< "$output"
}

# Prints "none" for an image from before the schema policy, else the oldest
# schema it upgrades and then every migration it knows. A policy that cannot be
# read whole is an error, never "none": the closing word shows that nothing was
# cut off, and an image with only part of a policy fails in Python.
read_image_policy() {
    local output
    output="$($compose_cmd run --rm --no-deps -T app python -c 'from app import db
if hasattr(db, "SCHEMA_FLOOR") or hasattr(db, "known_migrations"):
    print("odograph-schema-policy", db.SCHEMA_FLOOR, *sorted(db.known_migrations()), "end")
else:
    print("odograph-schema-policy", "none", "end")')" || return 1
    awk '
        $1 == "odograph-schema-policy" {
            answers++
            if ($NF != "end") bad = 1
            if (NF == 3 && $2 == "none") { policy = "none"; next }
            if (NF < 4) bad = 1
            for (i = 2; i < NF; i++) {
                if ($i !~ /^[0-9]+$/ || length($i) > 9) bad = 1
                if (i > 3 && $i + 0 <= $(i - 1) + 0) bad = 1
                if (i > 2) known[$i + 0] = 1
                policy = policy (i > 2 ? " " : "") ($i + 0)
            }
            if ($2 + 0 < 1) bad = 1
            for (i = 1; !bad && i <= $2 + 0; i++) if (!(i in known)) bad = 1
        }
        END { if (answers != 1 || bad) exit 1; print policy }
    ' <<< "$output"
}

# Prints the archive's state under an image's policy, as check_ledger in
# app/db.py decides it: "supported", "unversioned", or "unknown", "old" or
# "damaged" and the migration that shows it.
classify_archive() {
    awk -v policy="$1" -v ledger="$archive_versions" '
        BEGIN {
            count = split(policy, words, " ")
            floor = words[1] + 0
            for (i = 2; i <= count; i++) known[words[i] + 0] = 1
            total = split(ledger, rows, " ")
            for (i = 1; i <= total; i++) {
                version = rows[i] + 0
                applied[version] = 1
                if (version > newest) newest = version
                if (!(version in known) && (!unknown || version > highest)) { unknown = 1; highest = version }
            }
            for (gap = 1; gap <= floor && (gap in applied); gap++);
            if (!total) print "unversioned"
            else if (unknown) print "unknown " highest
            else if (gap > floor) print "supported"
            else if (gap > newest) print "old " newest
            else print "damaged " gap
        }
    '
}

load_archive_version
if ! image_policy="$(read_image_policy)"; then
    echo "error: could not read from the app image which schema versions it supports; nothing was changed. Check that the image is present and not damaged." >&2
    exit 1
fi
if [ "$image_policy" != "none" ]; then
    image_floor="${image_policy%% *}"
    image_version="${image_policy##* }"
    archive_state="$(classify_archive "$image_policy")" || archive_state=""
    case "$archive_state" in
        supported)
            # The app refuses such a database too (_check_new_install in
            # app/application_roles.py). Without either sign the archive is of a
            # 1.x database that never had its roles, which the app sets up.
            if ! toc_has schema:odograph_service \
                && { [ "$archive_version" -ge "$FIRST_2_0_MIGRATION" ] || toc_has role-setup; }; then
                echo "error: this archive is of a database that was set up before, but it lacks the managed role state (schema odograph_service). Nothing was changed. Use another backup." >&2
                exit 1
            fi
            if toc_has schema:odograph_service \
                && ! { toc_has table:odograph_service.managed_role_state && toc_has table:odograph_service.recovery_metadata; }; then
                echo "error: this archive lacks the managed role state (schema odograph_service is incomplete). Nothing was changed. Use another backup." >&2
                exit 1
            fi
            echo "Archive schema version $archive_version is supported by the app image (newest $image_version)."
            ;;
        unversioned)
            echo "error: this archive has no record of applied migrations, so it is not a backup of a versioned Odograph database. Nothing was changed." >&2
            exit 1
            ;;
        "unknown "*)
            unknown_version="${archive_state#* }"
            if [ "$unknown_version" -gt "$image_version" ]; then
                echo "error: this archive has schema version $archive_version, but the installed release only knows versions up to $image_version. Nothing was changed. Use the release that made the backup, or a later one." >&2
            else
                echo "error: this archive has migration $unknown_version, which the installed release does not know. Nothing was changed. Use a newer release that knows it." >&2
            fi
            exit 1
            ;;
        "old "*)
            echo "error: this archive has schema version $archive_version, but the oldest the installed release can upgrade is $image_floor. Nothing was changed. Restore it with the latest 1.x release, start that release once, then upgrade." >&2
            exit 1
            ;;
        "damaged "*)
            echo "error: this archive's record of applied migrations is damaged: migration ${archive_state#* } is missing although a later one is recorded. Nothing was changed. Restore the last good backup, and do not start any release on a database with this record." >&2
            exit 1
            ;;
        *)
            echo "error: could not check the archive's schema version against the app image; nothing was changed." >&2
            exit 1
            ;;
    esac
elif [ -n "$archive_version" ]; then
    if ! image_version="$(read_image_version)"; then
        echo "error: could not read the newest migration from the app image; nothing was changed. Check that the image is present." >&2
        exit 1
    fi
    if [ "$archive_version" -gt "$image_version" ]; then
        echo "error: this archive has schema version $archive_version, but the installed release only knows versions up to $image_version. Nothing was changed. Use the release that made the backup, or a later one." >&2
        exit 1
    fi
    echo "Archive schema version $archive_version is supported by the app image (newest $image_version)."
fi

owned_archive=0
if toc_has schema:odograph_service; then
    owned_archive=1
    # The app image as a one-off tool, never its server. This creates the
    # cluster's roles, which the archive's policies name. Migrations and grants
    # wait for finalize-restore, after the load.
    if ! $compose_cmd run --rm --no-deps -T app python -m app.application_roles prepare-restore; then
        echo "error: restricted role preparation failed; no archive SQL was applied. Use the application image matching this backup." >&2
        exit 1
    fi
fi

# Old archives install these extensions into schemas they do not create. Left
# behind by a failed load, the empty schemas do not stop a retry.
if [ -n "$bootstrap_sql" ]; then
    if ! $compose_cmd exec -T db psql -X -q -v ON_ERROR_STOP=1 -U mileage -d mileage -c "$bootstrap_sql"; then
        echo "error: could not create the extension schemas this archive needs; nothing was restored." >&2
        exit 1
    fi
fi

if ! archive_unchanged; then
    echo "error: $ARCHIVE changed after it was checked; nothing was restored. Wait for whatever writes it to finish, then run the same command again." >&2
    exit 1
fi

echo "Restoring $ARCHIVE into the mileage database in one transaction via: $compose_cmd exec -T db pg_restore ..."
# pg_restore owns the transaction and commits only after reading the whole
# archive. A pipe into psql could commit part of one that was cut short. After
# a failure the rest is read too, so that the output is not lost.
stage="loading"
set -m
# shellcheck disable=SC2016 # Expanded by the container's shell.
$compose_cmd exec -T db sh -c 'PGAPPNAME="$1" pg_restore --username=mileage --dbname=mileage --single-transaction --exit-on-error --no-owner --no-privileges; status=$?; cat > /dev/null; echo "odograph-restore-exit $status"; exit "$status"' sh "$load_name" < "$ARCHIVE" > "$load_output" &
load_pid=$!
set +m
load_status=0
wait "$load_pid" || load_status=$?
load_pid=""
load_result="$(read_load_result)"
if [ "$load_status" -ne 0 ] || [ "$load_result" != "0" ]; then
    archive_unchanged || echo "warning: $ARCHIVE changed while it was loading." >&2
    report_failed_load
    exit 1
fi
stage="loaded"
if ! archive_unchanged; then
    echo "error: $ARCHIVE changed while it was loading, so the restored data cannot be trusted. Keep the app stopped; restore into a fresh database once nothing writes the archive." >&2
    exit 1
fi

if [ "$owned_archive" -eq 1 ]; then
    if ! $compose_cmd run --rm --no-deps -T app python -m app.application_roles finalize-restore; then
        report_unfinished_restore
        exit 1
    fi
fi
if ! sign_out_restored_accounts; then
    report_unfinished_restore
    exit 1
fi
stage="done"

$compose_cmd exec -T db psql -U mileage -d mileage -v ON_ERROR_STOP=1 -c "ANALYZE;" > /dev/null

# The restore already committed by this point, so a missing ledger here is
# reported, not treated as a failure to roll back from.
restored_version="$($compose_cmd exec -T db psql -U mileage -d mileage -Atc \
    "SELECT COALESCE(max(version), 0) FROM schema_migrations" 2>/dev/null)" || restored_version=""
if [ -z "$restored_version" ]; then
    echo "WARNING: schema_migrations is missing after restore; this archive predates any migration." >&2
    restored_version="0"
fi
echo "Restored schema version: $restored_version"

recorded_version="${archive_version:-$restored_version}"
# What the restore applied. The highest version alone can miss a migration with
# a lower number.
added_versions=""
added_known=1
if [ -n "$archive_version" ]; then
    [ "$restored_version" != 0 ] || added_known=0
    archive_list="${archive_versions# }"
    added_versions="$($compose_cmd exec -T db psql -U mileage -d mileage -Atc \
        "SELECT string_agg(version::text, ', ' ORDER BY version) FROM schema_migrations WHERE version <> ALL('{${archive_list// /,}}'::int[])" 2>/dev/null)" || added_known=0
fi
manifest="${ARCHIVE}.manifest"
if [ -f "$manifest" ]; then
    manifest_version="$(grep -m1 '^schema_version=' "$manifest" | cut -d= -f2-)"
    # The archive's own record, since the restore may have migrated past it. A
    # mismatch is worth flagging loudly but must not undo an already-committed
    # restore.
    if [ -n "$manifest_version" ] && [ "$manifest_version" != "$recorded_version" ]; then
        echo "WARNING: manifest schema_version ($manifest_version) does not match the archive's schema_version ($recorded_version)." >&2
    fi
fi

if [ "$added_known" -eq 0 ]; then
    echo "WARNING: could not read which migrations the restore applied, so an older release may refuse the database." >&2
    echo "Restore complete. Next: start the release this restore used via: $compose_cmd up -d app"
elif [ "$restored_version" != "$recorded_version" ]; then
    echo "The restore migrated the database from schema version $recorded_version to $restored_version, so an older release refuses it."
    echo "Restore complete. Next: start the release this restore used via: $compose_cmd up -d app"
elif [ -n "$added_versions" ]; then
    echo "The restore applied migration $added_versions to the database, so a release without it refuses the database."
    echo "Restore complete. Next: start the release this restore used via: $compose_cmd up -d app"
else
    echo "Restore complete. Next: start the exact application release that produced this backup (or the documented upgrade target) via: $compose_cmd up -d app"
    # An image older than the schema policy leaves the migrations to its start,
    # and so does an archive from before the restricted roles.
    if [ -z "${image_version:-}" ] || [ "$restored_version" -lt "$image_version" ]; then
        echo "That release's own startup migrations, if any, will run from here forward."
    fi
fi
