#!/usr/bin/env bash
# Pull the app image named by compose.yaml and verify its cosign signature
# before it is started. Run from the installation directory (the one that
# holds compose.yaml), then run `docker compose up -d`; compose.yaml sets
# `pull_policy: never` for the app, so `up` uses only the image checked here.
#
# Usage:
#   scripts/verify_image.sh [--version vX.Y.Z]
#   scripts/verify_image.sh --track v1
#
# The app image in compose.yaml must be an exact release tag (vX.Y.Z) or a
# sha256 digest of ghcr.io/meandrousshark/odograph. The signature must come
# from this project's release workflow for that exact tag. A digest-pinned
# image has no tag to read, so --version names the release tag it belongs to.
#
# --track v1 is for an install whose override runs the floating v1 tag. It
# verifies v1 in the registry against any stable v1.x.y release before
# anything is pulled, pulls that one digest, and only then moves the local
# v1 tag to it.
#
# When an override is in effect (an override file beside compose.yaml,
# COMPOSE_FILE set in the environment or in .env, or COMPOSE_ENV_FILES set),
# the app service Compose renders must run the verified image and must not
# build one. With or without an override, its pull_policy must be never or
# missing, so that starting it cannot replace the image checked here. An app
# service with unresolved settings (`extends` or a YAML merge key) is refused.
#
# Without an override this reads compose.yaml itself, and refuses a file it
# cannot read with certainty; read_base_app states what it accepts.
#
# Compose frontends differ in which files they pick up by default. Unless
# COMPOSE_FILE is set in the environment, any other default Compose file
# beside compose.yaml is refused.
#
# Env vars:
#   CONTAINER_RUNTIME   override engine autodetection (docker, else podman)
#   COMPOSE_CMD         the command you start the app with, when it is not the
#                       engine's own (docker: "docker compose", podman:
#                       "podman-compose"); used only when an override is in effect
set -euo pipefail

IMAGE_REPO="ghcr.io/meandrousshark/odograph"
IDENTITY_REPO="MeandrousShark/odograph"
OIDC_ISSUER="https://token.actions.githubusercontent.com"
BASE_FILE="compose.yaml"
OVERRIDE_FILES=(compose.override.yaml compose.override.yml docker-compose.override.yaml docker-compose.override.yml)
# podman-compose merges each of these into compose.yaml when it exists.
OTHER_COMPOSE_FILES=(
    compose.yml docker-compose.yaml docker-compose.yml
    podman-compose.yaml podman-compose.yml
    container-compose.yaml container-compose.yml
    container-compose.override.yaml container-compose.override.yml
)

# Release tags are vX.Y.Z with an optional prerelease suffix. Floating
# aliases such as v1, v0.11 and latest do not match.
TAG_RE='^v[0-9]+\.[0-9]+\.[0-9]+(-[0-9A-Za-z.-]+)?$'
DIGEST_RE='^sha256:[0-9a-f]{64}$'

usage() {
    cat >&2 <<'USAGE'
usage: scripts/verify_image.sh [--version vX.Y.Z]
       scripts/verify_image.sh --track v1

Run from the installation directory. Reads the app image from compose.yaml,
pulls it, and verifies its cosign signature against the project's release
workflow identity. Prints the verified digest on success and exits non-zero
on any failure. Requires cosign and docker (or podman).

  --version vX.Y.Z   release tag the image belongs to; required only when
                     compose.yaml pins the app image by digest
  --track v1         for an install whose override runs the v1 tag: verify
                     v1 in the registry against a stable v1.x.y release,
                     pull that digest, then move the local v1 tag to it

With an override file beside compose.yaml, COMPOSE_FILE set (also in .env) or
COMPOSE_ENV_FILES set, it also asks Compose for the app image it will run
(this needs .env) and refuses when that image is not the verified one or the
app is built. It always refuses an app pull_policy other than never or
missing, and, unless COMPOSE_FILE is exported, any other default Compose file
beside compose.yaml. It refuses an app service that takes settings from extends
or a YAML merge key. Without an override it also refuses an app that is built,
and a compose.yaml whose YAML it cannot read with certainty.

Set CONTAINER_RUNTIME to choose the engine; otherwise docker is used when
present, else podman. Compose is asked through "docker compose" for docker and
podman-compose for podman. An explicit COMPOSE_CMD must be the same command you
start the app with, since another one may read the files differently.
USAGE
    exit "${1:-2}"
}

die() {
    echo "error: $*" >&2
    exit 1
}

VERSION=""
TRACK=""
TRACK_SET=0
while [ "$#" -gt 0 ]; do
    case "$1" in
        --version)
            [ "$#" -ge 2 ] || { echo "error: --version requires a value" >&2; usage; }
            VERSION="$2"; shift 2 ;;
        --track)
            [ "$#" -ge 2 ] || { echo "error: --track requires a value" >&2; usage; }
            TRACK="$2"; TRACK_SET=1; shift 2 ;;
        -h|--help) usage 0 ;;
        *) echo "error: unrecognized argument: $1" >&2; usage ;;
    esac
done
if [ "$TRACK_SET" -eq 1 ]; then
    [ "$TRACK" = v1 ] || { echo "error: --track accepts only v1" >&2; usage; }
    [ -z "$VERSION" ] || { echo "error: --track and --version cannot be combined" >&2; usage; }
fi

detect_engine() {
    if [ -n "${CONTAINER_RUNTIME:-}" ]; then
        echo "$CONTAINER_RUNTIME"
    elif command -v docker >/dev/null 2>&1; then
        echo docker
    elif command -v podman >/dev/null 2>&1; then
        echo podman
    else
        die "neither docker nor podman found on PATH; install one or set CONTAINER_RUNTIME."
    fi
}

# The frontend that goes with the engine. The other one may merge other files or
# print other settings than the one that starts the app.
detect_compose_cmd() {
    if [ -n "${COMPOSE_CMD:-}" ]; then
        echo "$COMPOSE_CMD"
        return
    fi
    case "${engine##*/}" in
        docker)
            docker compose version >/dev/null 2>&1 \
                || die "'docker compose' does not work, and it is what goes with $engine; install it, or set COMPOSE_CMD to the command you start the app with."
            echo "docker compose" ;;
        podman)
            command -v podman-compose >/dev/null 2>&1 \
                || die "podman-compose not found on PATH, and it is what goes with $engine; install it, or set COMPOSE_CMD to the command you start the app with."
            echo podman-compose ;;
        *) die "no Compose command is known for $engine; set COMPOSE_CMD to the command you start the app with." ;;
    esac
}

# Docker Compose also reads COMPOSE_FILE from .env, as `KEY=value` or
# `KEY: value`, with or without `export` and in more spellings than are worth
# listing. Any mention outside a plain comment counts: too many only means that
# Compose is asked. A `#` line with a quote or carriage return may be the end of
# a value that began earlier, so it is no plain comment.
env_sets_compose_file() {
    local line
    [ -f .env ] || return 1
    while IFS= read -r line || [ -n "$line" ]; do
        [[ "$line" == *COMPOSE_FILE* ]] || continue
        [[ "$line" =~ ^[[:space:]]*# && "$line" != *[\"\'$'\r']* ]] || return 0
    done < .env
    return 1
}

# A frontend may read files that this script would not know about. Only
# COMPOSE_FILE in the environment settles the choice for every frontend:
# podman-compose picks its files before it reads .env.
check_compose_files() {
    local file
    if [ -d "${COMPOSE_PROJECT_DIR:-}" ] && ! [ "$COMPOSE_PROJECT_DIR" -ef . ]; then
        die "COMPOSE_PROJECT_DIR names another directory ($COMPOSE_PROJECT_DIR), and Compose may read its files there. Unset it, or run this from that directory."
    fi
    [ -z "${COMPOSE_FILE:-}" ] || return 0
    for file in "${OTHER_COMPOSE_FILES[@]}"; do
        if [ -e "$file" ] || [ -L "$file" ]; then
            die "$file is beside $BASE_FILE, and Compose may merge it. Remove it, or export COMPOSE_FILE with the files you mean to run."
        fi
    done
}

override_in_effect() {
    local file
    [ -n "${COMPOSE_FILE:-}" ] && return 0
    # Docker Compose reads COMPOSE_FILE from the files this names, too.
    [ -n "${COMPOSE_ENV_FILES:-}" ] && return 0
    env_sets_compose_file && return 0
    for file in "${OVERRIDE_FILES[@]}"; do
        if [ -e "$file" ] || [ -L "$file" ]; then
            return 0
        fi
    done
    return 1
}

# Both readers print, for the app service, "image <ref>", "pull_policy <value>",
# "build" for any build key, and "inherits" for a merge key or `extends`.
#
# This one reads full `config` output, which both Compose frontends print in one
# regular layout (podman-compose 1.3.0 has no `config --images`).
rendered_app() {
    awk -v q="'" '
        function unquote(value,   first) {
            sub(/^[^:]*:[[:space:]]*/, "", value)
            sub(/[[:space:]]+(#.*)?$/, "", value)
            first = substr(value, 1, 1)
            if (length(value) >= 2 && (first == "\"" || first == q) && substr(value, length(value), 1) == first)
                value = substr(value, 2, length(value) - 2)
            return value
        }
        /^[[:space:]]*(#.*)?$/ { next }
        {
            match($0, /^ */)
            depth = RLENGTH
            text = substr($0, depth + 1)
        }
        depth == 0 { top = text; service_depth = -1; in_app = 0; next }
        top !~ /^["\047]?services["\047]?:[[:space:]]*(#.*)?$/ { next }
        service_depth < 0 { service_depth = depth }
        depth <= service_depth { in_app = (depth == service_depth && text ~ /^app:[[:space:]]*(#.*)?$/); key_depth = -1; next }
        !in_app { next }
        key_depth < 0 { key_depth = depth }
        depth != key_depth { next }
        text ~ /^build:/ { print "build"; next }
        text ~ /^image:/ { print "image " unquote(text) }
        text ~ /^["\047]?pull_policy["\047]?[[:space:]]*:/ { print "pull_policy " unquote(text) }
        text ~ /^["\047]?(<<|extends)["\047]?[[:space:]]*:/ { print "inherits" }
    '
}

# Reads compose.yaml when no frontend resolves it. It accepts only YAML in which
# each line shows by itself what it is, and otherwise prints "unclear <reason>":
#
# - one document whose top level is a block mapping at column 0; no `include`
# - every line is a comment, `key:`, `key: value`, or either after one or more
#   `- `, or `- value`; a key is plain or quoted, with no spaces or escapes
# - a value ends on its line: plain, quoted, or a balanced [...] or {...}
# - block scalars (`|` and `>`) may hold anything, anchors, aliases and tags may
#   start a value, and merge keys may sit outside the services and app mappings
# - one `services` key, one `app` in it, neither with a value on its line, and
#   no key twice in either or in app
# - in app no `profiles`, and `image` and `pull_policy` only as a plain word,
#   with or without quotes
# - no control characters, no tabs outside block scalars and comments, and no
#   other line breaks than a newline
#
# This does not validate the rest: brackets in a flow value are only counted, so
# `[a}` passes. Compose rejects such a file, and then nothing starts.
read_base_app() {
    LC_ALL=C awk '
        function unclear(why) {
            print "unclear line " NR ": " why
            stopped = 1
            exit
        }
        # Whether a flow value closes on this line, with nothing after it.
        function flow_closes(v,   level, start) {
            level = 0
            start = 1
            while (v != "") {
                if (match(v, /^ +/)) {
                    v = substr(v, RLENGTH + 1)
                    if (v ~ /^#/) return 0
                } else if (v ~ /^["\047]/) {
                    if (!start || !(match(v, /^"([^"\\]|\\.)*"/) || match(v, /^\047([^\047]|\047\047)*\047/))) return 0
                    v = substr(v, RLENGTH + 1)
                    start = 0
                } else if (v ~ /^[[{]/) {
                    level++
                    v = substr(v, 2)
                    start = 1
                } else if (v ~ /^[]}]/) {
                    v = substr(v, 2)
                    start = 0
                    if (--level == 0) return v ~ /^ *$/ || v ~ /^ +#/
                } else if (v ~ /^,/) {
                    v = substr(v, 2)
                    start = 1
                } else {
                    match(v, /^[^][{}, ]+/)
                    start = (substr(v, RLENGTH, 1) == ":")
                    v = substr(v, RLENGTH + 1)
                }
            }
            return 0
        }
        # Sets kind to "open" (nothing on this line), "block" or "whole".
        function classify(v) {
            while (v ~ /^[&!]/) sub(/^[^ ]+ */, "", v)
            if (v == "" || v ~ /^#/) kind = "open"
            else if (v ~ /^[|>][-+0-9]*( +#.*)?$/) kind = "block"
            else if (v ~ /^["\047]/) {
                if (v !~ /^"([^"\\]|\\.)*"( +#.*)?$/ && v !~ /^\047([^\047]|\047\047)*\047( +#.*)?$/)
                    unclear("a quoted value does not end on its line")
                kind = "whole"
            } else if (v ~ /^[[{]/) {
                if (!flow_closes(v)) unclear("a [...] or {...} value does not end on its line")
                kind = "whole"
            } else if (v ~ /^[?]( |$)/ || v ~ /^[]}|>%@`,]/) unclear("unsupported YAML syntax")
            else kind = "whole"
        }
        # The word an app key holds, without quotes or a comment.
        function word(name, v) {
            sub(/(^| +)#.*$/, "", v)
            if (v ~ /^".*"$/ || v ~ /^\047.*\047$/) v = substr(v, 2, length(v) - 2)
            if (v !~ "^([A-Za-z0-9][A-Za-z0-9._/:@-]*)?$") unclear("`" name "` is not a plain word")
            return v
        }
        BEGIN { block = -1; done = -1; service_depth = key_depth = -1 }
        {
            text = $0
            gsub(/\t/, "", text)
            if (text ~ /[[:cntrl:]]|\302[\200-\237]|\342\200[\250\251]/)
                unclear("a control character or a line break other than a newline")
        }
        /^ *$/ { next }
        {
            match($0, /^ */)
            depth = RLENGTH
            text = substr($0, depth + 1)
        }
        block >= 0 && depth > block { next }
        { block = -1 }
        text ~ /^#/ { next }
        index($0, "\t") { unclear("a tab") }
        !begun && /^--- *$/ { begun = 1; next }
        { begun = 1 }
        !rooted && depth > 0 { unclear("the first key is indented") }
        { rooted = 1 }
        done >= 0 && depth > done { unclear("a value continues on another line") }
        {
            sub(/ +$/, "", text)
            column = depth
            items = 0
            while (text ~ /^-( |$)/) {
                items++
                match(text, /^- */)
                column += RLENGTH
                text = substr(text, RLENGTH + 1)
            }
            key = ""
            value = text
            if (match(text, /^([A-Za-z0-9_.\/][A-Za-z0-9_.\/-]*|"[A-Za-z0-9_.\/ -]+"|\047[A-Za-z0-9_.\/ -]+\047|<<|"<<"|\047<<\047) *:( |$)/)) {
                key = substr(text, 1, RLENGTH)
                # Some awks also read the class above as holding a backslash.
                if (index(key, "\\")) unclear("an escape in a key")
                value = substr(text, RLENGTH + 1)
                sub(/^ +/, "", value)
                sub(/ *: ?$/, "", key)
                gsub(/["\047]/, "", key)
            } else if (!items) unclear("not a plain `key:` line")
            classify(value)
            # A nested key holds its value at its own column, an item at its dash.
            if (key == "" && items) column = depth
            block = (kind == "block") ? column : -1
            done = (kind == "whole") ? column : -1
        }
        depth == 0 {
            in_services = in_app = 0
            if (items) next
            if (key == "<<" || key == "include") unclear("`" key "` at the top level")
            if (key != "services") next
            if (services++) unclear("a second `services` key")
            if (value !~ /^(#.*)?$/) unclear("`services` has a value on its line")
            in_services = 1
            next
        }
        !in_services { next }
        service_depth < 0 { service_depth = depth }
        depth < service_depth { unclear("uneven indentation") }
        depth == service_depth {
            in_app = 0
            if (items) unclear("`services` is not a plain mapping")
            if (key == "<<") unclear("a merge key among the services")
            if (key != "app") next
            if (apps++) unclear("a second `app` service")
            if (value !~ /^(#.*)?$/) unclear("`app` has a value on its line")
            in_app = 1
            next
        }
        !in_app { next }
        key_depth < 0 { key_depth = depth }
        depth < key_depth { unclear("uneven indentation") }
        depth > key_depth || items { next }
        seen[key]++ { unclear("`" key "` twice in the app service") }
        key == "<<" || key == "extends" { print "inherits" }
        key == "build" { print "build" }
        key == "profiles" { unclear("`profiles` can leave the app service out") }
        key == "image" || key == "pull_policy" {
            value = word(key, value)
            print key " " value
        }
        END { if (!stopped && !apps) print "unclear no app service" }
    ' "$BASE_FILE"
}

# Dies unless compose.yaml is one that read_base_app can read.
base_app() {
    local parsed line
    parsed="$(read_base_app)" || die "could not read $BASE_FILE."
    while IFS= read -r line; do
        case "$line" in
            unclear*) die "cannot tell for certain what $BASE_FILE runs (${line#unclear }). Rewrite it as the release has it and re-run." ;;
        esac
    done <<< "$parsed"
    printf '%s\n' "$parsed"
}

# The image that compose.yaml itself names. With an override, Compose's own
# output is checked against it.
app_image() {
    local parsed line image=""
    if override_in_effect; then
        parsed="$(rendered_app < "$BASE_FILE")"
    else
        parsed="$(base_app)" || exit 1
    fi
    while IFS= read -r line; do
        case "$line" in "image "*) image="${line#image }" ;; esac
    done <<< "$parsed"
    printf '%s\n' "$image"
}

# Refuses an app service whose other settings this cannot see.
check_inherits() {
    [[ $'\n'"$1"$'\n' != *$'\ninherits\n'* ]] \
        || die "the app service takes settings from elsewhere ('extends' or a '<<' merge key), and $2. Write them out in the app service and re-run."
}

# Refuses a pull_policy that lets a later `up` fetch or build another image.
check_pull_policy() {
    local line
    while IFS= read -r line; do
        case "$line" in
            "pull_policy never"|"pull_policy missing") ;;
            pull_policy*) die "the app service has pull_policy '${line#pull_policy }', so starting it could replace the verified image. Set it to never or missing and re-run." ;;
        esac
    done <<< "$1"
}

# Refuses unless the app service Compose will run uses exactly $1 and builds
# nothing. Without an override, that is the image compose.yaml names.
check_run_image() {
    local expected="$1" compose_cmd config parsed line running="" build=0
    if ! override_in_effect; then
        running="$(app_image)" || exit 1
        [ "$running" = "$expected" ] \
            || die "compose.yaml runs '${running:-no app image}', not $expected; add the compose.override.yaml that names $expected first."
        parsed="$(base_app)" || exit 1
        check_inherits "$parsed" "this script does not follow them"
        [[ $'\n'"$parsed"$'\n' != *$'\nbuild\n'* ]] \
            || die "$BASE_FILE builds the app image; a built image carries no release signature. Remove the build key and re-run."
        check_pull_policy "$parsed"
        return 0
    fi
    [ -f .env ] || die "an override is in effect, and checking the image it runs needs .env, which is missing; run this from the installation directory that holds .env."
    compose_cmd="$(detect_compose_cmd)"
    echo "An override is in effect; asking $compose_cmd for the app image it will run"
    # $compose_cmd is deliberately unquoted so "docker compose" splits in two.
    config="$($compose_cmd config)" || die "$compose_cmd config failed; fix the Compose files and re-run."
    parsed="$(rendered_app <<< "$config")"
    while IFS= read -r line; do
        case "$line" in
            build) build=1 ;;
            "image "*) running="${line#image }" ;;
        esac
    done <<< "$parsed"
    [ "$build" -eq 0 ] || die "an override builds the app image; a built image carries no release signature. Remove the build override and re-run."
    [ -n "$running" ] || die "could not read the app image from $compose_cmd config."
    [ "$running" = "$expected" ] \
        || die "an override replaces the app image: Compose will run '$running', not the verified $expected. Remove the override or make it name $expected."
    check_inherits "$parsed" "$compose_cmd config does not resolve them"
    check_pull_policy "$parsed"
}

command -v cosign >/dev/null 2>&1 \
    || die "cosign not found on PATH; install it from https://docs.sigstore.dev/cosign/system_config/installation/ and re-run."
engine="$(detect_engine)"
command -v "$engine" >/dev/null 2>&1 || die "container engine '$engine' not found on PATH."
# podman-compose runs Podman's images, so checking Docker's would prove nothing.
# A `docker` that is really Podman says so in its version. The other way around
# is fine: Docker Compose can drive Podman through its socket.
if [ "${COMPOSE_CMD:-}" = podman-compose ] && [[ "$("$engine" --version 2>/dev/null)" == "Docker version"* ]]; then
    die "COMPOSE_CMD=podman-compose starts the app with Podman, but this would check the image in $engine. Set CONTAINER_RUNTIME=podman, or COMPOSE_CMD='docker compose'."
fi

# Prints each distinct sha256 digest that cosign's verified payloads name.
signed_digests() {
    local rest="$1" seen=" " digest
    local re='"docker-manifest-digest":[[:space:]]*"(sha256:[0-9a-f]{64})"'
    while [[ "$rest" =~ $re ]]; do
        digest="${BASH_REMATCH[1]}"
        rest="${rest#*"${BASH_REMATCH[0]}"}"
        case "$seen" in *" $digest "*) continue ;; esac
        seen="$seen$digest "
        echo "$digest"
    done
}

# The identity regexp is literal on purpose: this repository's release
# workflow at a stable v1.x.y tag, never a prerelease or another major.
verify_v1() {
    cosign verify \
        --certificate-identity-regexp '^https://github\.com/MeandrousShark/odograph/\.github/workflows/release\.yml@refs/tags/v1\.[0-9]+\.[0-9]+$' \
        --certificate-oidc-issuer "$OIDC_ISSUER" \
        "$1"
}

track_v1() {
    local floating="${IMAGE_REPO}:v1" output digests digest
    check_run_image "$floating"

    echo "Verifying $floating in the registry"
    output="$(verify_v1 "$floating")" \
        || die "signature verification FAILED for $floating; nothing was pulled and the local v1 tag is unchanged."
    digests="$(signed_digests "$output")"
    if [ -z "$digests" ] || [[ "$digests" == *$'\n'* ]]; then
        die "$floating did not resolve to exactly one signed digest; nothing was pulled and the local v1 tag is unchanged."
    fi
    digest="$digests"

    output="$(verify_v1 "${IMAGE_REPO}@${digest}")" \
        || die "signature verification FAILED for ${IMAGE_REPO}@${digest}; nothing was pulled and the local v1 tag is unchanged."
    [ "$(signed_digests "$output")" = "$digest" ] \
        || die "the signature for ${IMAGE_REPO}@${digest} names another digest; nothing was pulled and the local v1 tag is unchanged."

    echo "Pulling ${IMAGE_REPO}@${digest} with $engine"
    "$engine" pull "${IMAGE_REPO}@${digest}" \
        || die "could not pull ${IMAGE_REPO}@${digest}; the local v1 tag is unchanged."
    "$engine" tag "${IMAGE_REPO}@${digest}" "$floating" \
        || die "could not move the local $floating tag to ${IMAGE_REPO}@${digest}."

    echo "verified: ${IMAGE_REPO}@${digest}"
    echo "signer: release.yml in $IDENTITY_REPO at a v1.x.y tag"
    echo "local $floating now points at ${IMAGE_REPO}@${digest}"
}

[ -f "$BASE_FILE" ] || die "$BASE_FILE not found; run this from the installation directory."
check_compose_files
if [ "$TRACK_SET" -eq 1 ]; then
    track_v1
    exit 0
fi
ref="$(app_image)" || exit 1
[ -n "$ref" ] || die "could not find the app image in $BASE_FILE."

# Split the reference into repository and either a tag or a digest.
tag=""
pinned_digest=""
case "$ref" in
    *@*)
        name="${ref%%@*}"
        pinned_digest="${ref#*@}"
        case "${name##*/}" in
            *:*) die "app image '$ref' has both a tag and a digest; use either a tag or a digest." ;;
        esac
        [[ "$pinned_digest" =~ $DIGEST_RE ]] \
            || die "app image '$ref' has an invalid digest; expected sha256: followed by 64 hex digits."
        ;;
    *)
        name="${ref%:*}"
        tag="${ref##*:}"
        [[ "$tag" =~ $TAG_RE ]] \
            || die "app image '$ref' must be an exact release tag such as vX.Y.Z or a sha256 digest, not a floating alias."
        ;;
esac
[ "$name" = "$IMAGE_REPO" ] \
    || die "app image repository '$name' is not $IMAGE_REPO; this script verifies only that image, signed by $IDENTITY_REPO."

if [ -n "$tag" ]; then
    if [ -n "$VERSION" ] && [ "$VERSION" != "$tag" ]; then
        die "--version $VERSION does not match the compose.yaml tag $tag."
    fi
    VERSION="$tag"
fi
[ -n "$VERSION" ] || die "compose.yaml pins the app image by digest; pass --version vX.Y.Z naming its release tag."
[[ "$VERSION" =~ $TAG_RE ]] || die "--version '$VERSION' is not an exact release tag such as vX.Y.Z."

identity="https://github.com/${IDENTITY_REPO}/.github/workflows/release.yml@refs/tags/${VERSION}"

check_run_image "$ref"

echo "Pulling $ref with $engine"
"$engine" pull "$ref" || die "could not pull $ref."

inspect_out="$("$engine" image inspect \
    --format '{{range .RepoDigests}}{{.}}{{"\n"}}{{end}}' "$ref")" \
    || die "could not inspect the pulled image $ref."

# An index pulled by tag can list more than one digest (the index and a
# platform manifest); each is signed, so each one found is verified.
digests=()
while IFS= read -r line; do
    case "$line" in
        "$IMAGE_REPO"@sha256:*)
            d="${line#*@}"
            [[ "$d" =~ $DIGEST_RE ]] || continue
            if [ -n "$pinned_digest" ] && [ "$d" != "$pinned_digest" ]; then
                continue
            fi
            digests+=("$d")
            ;;
    esac
done <<< "$inspect_out"
[ "${#digests[@]}" -gt 0 ] || die "the pulled image has no $IMAGE_REPO repository digest; it cannot be verified."

for d in "${digests[@]}"; do
    if ! cosign verify \
        --certificate-identity "$identity" \
        --certificate-oidc-issuer "$OIDC_ISSUER" \
        "${IMAGE_REPO}@${d}" >/dev/null; then
        die "signature verification FAILED for ${IMAGE_REPO}@${d}; do not start this image."
    fi
done

for d in "${digests[@]}"; do
    echo "verified: ${IMAGE_REPO}@${d}"
done
echo "signer: $identity"
