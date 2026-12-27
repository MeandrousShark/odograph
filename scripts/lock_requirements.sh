#!/usr/bin/env bash
# Regenerate requirements.lock with hashes inside the Dockerfile's pinned base.
set -euo pipefail

PIP_TOOLS_VERSION=7.7.0

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$root"
base="$(sed -n 's/^FROM \(docker\.io\/library\/python:3\.13-slim@sha256:[0-9a-f]\{64\}\)$/\1/p' Dockerfile)"
[ -n "$base" ] || {
    echo "could not read the pinned python:3.13-slim base from Dockerfile" >&2
    exit 1
}
engine="${CONTAINER_ENGINE:-podman}"

# pip-compile keeps the pins already in requirements.lock unless told to
# upgrade; pass --upgrade or --upgrade-package NAME through to change them.
# The container runs as root, so under rootful Docker the new lock would belong
# to root and the write below would fail. It gets the owner of requirements.txt,
# which a rootless engine already gives it. A failed compile leaves the old lock.
"$engine" run --rm -v "$root:/src:Z" -w /src "$base" sh -c '
    pip install -q --root-user-action=ignore --disable-pip-version-check \
        "pip-tools==$0" &&
    pip-compile -q --no-header --generate-hashes --strip-extras \
        --output-file requirements.lock "$@" requirements.txt &&
    chown --reference=requirements.txt requirements.lock
' "$PIP_TOOLS_VERSION" "$@"

body="$(cat requirements.lock)"
{
    echo "# Exact runtime dependency lock for the container image. It carries the"
    echo "# hash of every published file of each pinned version, so the image"
    echo "# installs it with --require-hashes on linux/amd64 and linux/arm64."
    echo "# requirements.txt stays the human-edited source; this file is generated."
    echo "#"
    echo "# Resolved by pip-tools $PIP_TOOLS_VERSION inside the pinned base image"
    echo "#   $base"
    echo "# Regenerate with:"
    echo "#   scripts/lock_requirements.sh"
    echo "# which runs:"
    echo "#   podman run --rm -v \"\$PWD:/src:Z\" -w /src $base \\"
    echo "#     sh -c 'pip install pip-tools==$PIP_TOOLS_VERSION && pip-compile \\"
    echo "#       --no-header --generate-hashes --strip-extras \\"
    echo "#       --output-file requirements.lock requirements.txt'"
    printf '%s\n' "$body"
} > requirements.lock
