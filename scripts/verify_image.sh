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
# missing, so that starting it cannot replace the image checked here. Without
# an override nothing resolves compose.yaml, so an app service that takes
# settings from a YAML merge key or `extends` is refused.
#
# Compose frontends differ in which files they pick up by default. Unless
# COMPOSE_FILE is set in the environment, any other default Compose file
# beside compose.yaml is refused.
#
# Env vars:
#   CONTAINER_RUNTIME   override engine autodetection (docker, else podman)
#   COMPOSE_CMD         override compose command autodetection, e.g.
#                       "podman-compose"; used only when an override is in effect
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
beside compose.yaml. Without an override it also refuses an app service that
uses a YAML merge key or extends.

Set CONTAINER_RUNTIME to choose the engine; otherwise docker is used when
present, else podman. Set COMPOSE_CMD to choose the Compose command.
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

app_image() {
    # Mirrors scripts/check_release_contract.py: the first "image:" line of
    # the "app:" service, two levels of indentation in.
    awk '
        /^  [A-Za-z0-9_-]+:$/ { in_app = ($0 == "  app:"); next }
        in_app && /^    image:[[:space:]]*[^[:space:]]+[[:space:]]*$/ {
            sub(/^    image:[[:space:]]*/, "")
            sub(/[[:space:]]+$/, "")
            print
            exit
        }
    ' "$BASE_FILE"
}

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

# Both Compose frontends also read COMPOSE_FILE from .env.
env_sets_compose_file() {
    local line
    [ -f .env ] || return 1
    while IFS= read -r line || [ -n "$line" ]; do
        [[ "$line" =~ ^[[:space:]]*(export[[:space:]]+)?COMPOSE_FILE[[:space:]]*= ]] && return 0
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

# Reads the app service from compose.yaml or from full `config` output, which
# both Compose frontends print (podman-compose 1.3.0 has no `config --images`).
# Prints "image <ref>", "pull_policy <value>", "build" for any build key, and
# "inherits" for a merge key or `extends`, which this does not follow.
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
        depth <= service_depth { in_app = (depth == service_depth && text == "app:"); key_depth = -1; next }
        !in_app { next }
        key_depth < 0 { key_depth = depth }
        depth != key_depth { next }
        text ~ /^build:/ { print "build"; next }
        text ~ /^image:/ { print "image " unquote(text) }
        text ~ /^["\047]?pull_policy["\047]?[[:space:]]*:/ { print "pull_policy " unquote(text) }
        text ~ /^["\047]?(<<|extends)["\047]?[[:space:]]*:/ { print "inherits" }
    '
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
        running="$(app_image)"
        [ "$running" = "$expected" ] \
            || die "compose.yaml runs '${running:-no app image}', not $expected; add the compose.override.yaml that names $expected first."
        parsed="$(rendered_app < "$BASE_FILE")"
        [[ $'\n'"$parsed" == *$'\nimage '* ]] || die "could not read the app service in $BASE_FILE."
        [[ $'\n'"$parsed"$'\n' != *$'\ninherits\n'* ]] \
            || die "the app service in $BASE_FILE takes settings from elsewhere (a '<<' merge key or 'extends'), which this script does not follow. Write them out in the app service and re-run."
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
    check_pull_policy "$parsed"
}

command -v cosign >/dev/null 2>&1 \
    || die "cosign not found on PATH; install it from https://docs.sigstore.dev/cosign/system_config/installation/ and re-run."
engine="$(detect_engine)"
command -v "$engine" >/dev/null 2>&1 || die "container engine '$engine' not found on PATH."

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
ref="$(app_image)"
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
