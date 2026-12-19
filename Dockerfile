# Pinned to the OCI image index, not an architecture-specific child
# manifest, so the same immutable reference resolves correctly for both
# linux/amd64 and linux/arm64. requirements.lock is resolved inside this exact
# base and carries hashes for both architectures' files; regenerate it with
# scripts/lock_requirements.sh after changing this digest.
# Digest confirmed 2026-10-12 from Docker Hub for python:3.13-slim.
# A digest pin is reproducible but frozen, so it stops receiving the base
# distribution's rebuilt packages and eventually fails the release image scan
# on findings that are fixed upstream. Re-resolve it as part of preparing a
# release rather than waiting for the scan to block, and re-verify both target
# platforms with:
#   skopeo inspect --raw docker://docker.io/library/python:3.13-slim | sha256sum
#   skopeo inspect --raw docker://docker.io/library/python@sha256:<resolved-digest>
# Resolve it with skopeo rather than `podman pull` plus RepoDigests: that pair
# reports the child manifest for the host's own architecture, so pinning what
# it prints silently produces a single-architecture base. The correct value has
# mediaType application/vnd.oci.image.index.v1+json and lists both linux/amd64
# and linux/arm64.
FROM docker.io/library/python:3.13-slim@sha256:70729b46c69b4f1e97c4822c1af3df53a1476cf5ddc6c087c0c10bc3a5678c2f

# The pinned base predates available Debian security fixes in these packages
# (liblzma5 for its pending Debian security update; apt and libapt-pkg7.0 for
# CVE-2026-109518; zlib1g for CVE-2026-85091 and CVE-2026-76844; the OpenSSL
# packages for CVE-2026-107494 and CVE-2026-124709; libzstd1 for
# CVE-2026-124851; libc6 and libc-bin for CVE-2026-136270; login.defs and passwd
# for CVE-2026-150246). Upgrade only the affected packages; remove this layer
# when the base includes their fixes.
RUN apt-get update \
    && apt-get install -y --no-install-recommends --only-upgrade \
        liblzma5 apt libapt-pkg7.0 zlib1g \
        libssl3t64 openssl openssl-provider-legacy libzstd1 \
        libc6 libc-bin login.defs passwd \
    && rm -rf /var/lib/apt/lists/*

# VERSION/GIT_REVISION default to dev values so unlabeled local builds still
# work; the release build supplies both explicitly. The release builds
# linux/amd64 and linux/arm64, each on a runner of that architecture. A local
# build targets the build host's own architecture unless --platform names the
# architecture of the host that will run the image:
#   podman build --platform linux/amd64 --build-arg VERSION=v0.1.0 \
#     --build-arg GIT_REVISION=$(git rev-parse HEAD) \
#     -t your-registry.example.com/odograph:v0.1.0 .
ARG VERSION=dev
ARG GIT_REVISION=unknown
ENV APP_VERSION=$VERSION \
    APP_GIT_REVISION=$GIT_REVISION
LABEL org.opencontainers.image.source="https://github.com/MeandrousShark/odograph" \
      org.opencontainers.image.version=$VERSION \
      org.opencontainers.image.revision=$GIT_REVISION

WORKDIR /srv/odograph
# requirements.lock (not requirements.txt) so the image installs the exact
# versions pinned against this base image, and only files whose hashes the
# lock records; requirements.txt stays as the human-edited source for the dev
# venv workflow and for regenerating the lock.
COPY requirements.txt requirements.lock ./
# pip is removed once the dependencies are installed. Nothing at runtime uses
# it: the image starts uvicorn as an unprivileged user and never resolves or
# installs a package. Removing it also removes pip's vendored copies of
# msgpack and setuptools, which the base image's own pip declares in a
# CycloneDX SBOM and which an image scanner therefore reports as fixable
# findings against this image even though no code path can reach them. Deleting
# the vendored code is the honest fix; suppressing the report is not. An
# operator who needs a package inside a running container should rebuild the
# image rather than mutate a running one.
RUN pip install --no-cache-dir --require-hashes -r requirements.lock \
    && python -m pip uninstall -y pip \
    && rm -rf /usr/local/lib/python3.13/site-packages/pip

COPY app/ app/
COPY migrations/ migrations/
COPY static/ static/
COPY scripts/sql/account_bootstrap.sql scripts/sql/account_admission.sql \
    scripts/sql/tracking_admission.sql scripts/sql/member_invitations.sql \
    scripts/sql/oidc_attempts.sql scripts/sql/oidc_methods.sql \
    scripts/sql/account_lifecycle.sql scripts/sql/
# compose.try.yaml seeds its throwaway database from the image, so the local
# trial needs no clone. The script refuses non-loopback database hosts.
COPY scripts/dev_seed.py scripts/

# Fixed numeric UID/GID, not a named user: rootless Podman and rootful Docker
# both map a numeric identity the same way, while a name would need an
# /etc/passwd entry the image may or may not carry consistently. The app
# writes report spools to a private directory below /tmp by default. An
# operator-selected spool mount must be owned by this identity with mode 0700.
# Root's default umask leaves copied sources and installed packages readable.
RUN groupadd --gid 10001 odograph \
    && useradd --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin odograph
USER 10001:10001

EXPOSE 8000
# --proxy-headers so OIDC redirect URIs use the external https:// scheme
# set by Caddy's X-Forwarded-* headers.
CMD ["uvicorn", "app.main:create_app", "--factory", \
     "--host", "0.0.0.0", "--port", "8000", \
     "--proxy-headers", "--log-config", "app/logging_config.json"]
