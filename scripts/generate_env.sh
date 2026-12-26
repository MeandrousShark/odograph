#!/usr/bin/env bash
# Generates a fresh .env from .env.example, filling the instance secrets
# with high-entropy random values. Refuses to run if .env already exists:
# regenerating secrets under a live deployment would invalidate the running
# database password, ingest credential, and session signing key out from
# under the operator without warning.
set -euo pipefail
umask 077

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_EXAMPLE="$REPO_ROOT/.env.example"
ENV_FILE="$REPO_ROOT/.env"

# -L also catches a symlink whose target does not exist, which -e misses.
if [ -L "$ENV_FILE" ]; then
    echo "error: $ENV_FILE is a symlink; refusing to write secrets through it." >&2
    echo "Remove the link first." >&2
    exit 1
fi
if [ -e "$ENV_FILE" ]; then
    echo "error: $ENV_FILE already exists; refusing to overwrite it." >&2
    echo "Delete or move it first if you really want a fresh set of secrets." >&2
    exit 1
fi

if [ ! -e "$ENV_EXAMPLE" ]; then
    echo "error: $ENV_EXAMPLE not found." >&2
    exit 1
fi

# Compose names the database volume after the project, by default the directory.
# Saving that name keeps the volume if the directory is renamed or moved. This
# form means the same to Docker Compose and podman-compose.
PROJECT_NAME="$(DIRECTORY="${REPO_ROOT##*/}" LC_ALL=C awk 'BEGIN {
    name = tolower(ENVIRON["DIRECTORY"])
    gsub(/[^a-z0-9_-]/, "", name)
    sub(/^[_-]+/, "", name)
    print name
}')"
if [ -z "$PROJECT_NAME" ]; then
    echo "error: cannot make a Compose project name from the directory name '${REPO_ROOT##*/}'." >&2
    echo "Rename the directory to include a letter or digit from a-z or 0-9, then run this again." >&2
    exit 1
fi

random_secret() {
    if command -v openssl >/dev/null 2>&1; then
        openssl rand -base64 32
    elif command -v python3 >/dev/null 2>&1; then
        python3 -c "import secrets; print(secrets.token_urlsafe(32))"
    else
        echo "error: OpenSSL or Python 3 is required to generate secrets." >&2
        return 1
    fi
}

random_uri_secret() {
    if command -v openssl >/dev/null 2>&1; then
        openssl rand -hex 32
    elif command -v python3 >/dev/null 2>&1; then
        python3 -c "import secrets; print(secrets.token_hex(32))"
    else
        echo "error: OpenSSL or Python 3 is required to generate secrets." >&2
        return 1
    fi
}

# Single source of truth for which variables get generated secrets. The awk
# substitution and the printed summary both derive from this array, so a
# later change to the set can't update one and miss the other.
GENERATED_VARS=(POSTGRES_PASSWORD INGEST_PASSWORD SESSION_SECRET)

# This value is interpolated directly into DATABASE_URL. Hex retains 256
# bits of entropy without URI delimiters that would change its parse.
# shellcheck disable=SC2034  # Exported to awk below.
POSTGRES_PASSWORD="$(random_uri_secret)"
# shellcheck disable=SC2034  # Exported to awk below.
INGEST_PASSWORD="$(random_secret)"
# shellcheck disable=SC2034  # Exported to awk below.
SESSION_SECRET="$(random_secret)"

# awk generates the whole file in one pass rather than editing in place:
# BSD sed (macOS) and GNU sed (Linux) take incompatible -i syntax, and
# writing fresh output sidesteps that difference entirely. The secrets reach
# awk through its environment, never its arguments, which other local users
# can read from the process list.
awk_program=""
for var in "${GENERATED_VARS[@]}"; do
    awk_program+="/^${var}=/ { print \"${var}=\" ENVIRON[\"${var}\"]; next } "
done
awk_program+="{ print }"

# noclobber makes the redirect fail rather than follow a symlink or replace
# a file created since the checks above.
(
    export "${GENERATED_VARS[@]}"
    set -C
    {
        awk "$awk_program" "$ENV_EXAMPLE"
        printf '\n# Names the containers and the database volume. Changing it starts a new,\n# empty database; the old volume stays.\nCOMPOSE_PROJECT_NAME=%s\n' "$PROJECT_NAME"
    } > "$ENV_FILE"
)

# Secrets are inside; not world/group readable. The restrictive umask above
# also protects the file between creation and this explicit final mode.
chmod 600 "$ENV_FILE"

cat <<EOF
Generated $ENV_FILE with fresh random values for:
$(printf '  %s\n' "${GENERATED_VARS[@]}")

Compose project name: $PROJECT_NAME

Still needs your own input before starting the stack. See README.md for the
install walkthrough and docs/configuration.md for every optional setting:
  - DISPLAY_TZ
  - FORWARDED_ALLOW_IPS (only if you're not using the loopback-bound
    reverse-proxy setup; see docs/reverse-proxy.md)
  - Optional services remain disabled and unset: OIDC, reverse geocoding,
    ntfy, and email. Add only the settings you need from
    docs/configuration.md
  - OSRM (road-snapping), opt-in; see docs/osrm.md
EOF
