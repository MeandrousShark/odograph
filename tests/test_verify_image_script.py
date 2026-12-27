"""scripts/verify_image.sh and the compose settings it depends on."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "verify_image.sh"
COMPOSE = ROOT / "compose.yaml"
REPO = "ghcr.io/meandrousshark/odograph"
DIGEST = "sha256:" + "a" * 64
OTHER_DIGEST = "sha256:" + "b" * 64
ISSUER = "https://token.actions.githubusercontent.com"

_FAKE_ENGINE = r"""#!/bin/sh
printf '%s %s\n' "${0##*/}" "$*" >> "$FAKE_LOG"
case "$1 $2" in
    "--version ") echo "${FAKE_VERSION:-}" ;;
    "pull "*) exit "${FAKE_PULL_EXIT:-0}" ;;
    "tag "*) exit "${FAKE_TAG_EXIT:-0}" ;;
    "image inspect") printf '%b' "$FAKE_INSPECT"; exit "${FAKE_INSPECT_EXIT:-0}" ;;
    "compose version") exit "${FAKE_COMPOSE_VERSION_EXIT:-0}" ;;
    "compose config") printf '%b' "$FAKE_CONFIG"; exit "${FAKE_CONFIG_EXIT:-0}" ;;
esac
exit 0
"""
_FAKE_PODMAN_COMPOSE = r"""#!/bin/sh
printf 'podman-compose %s\n' "$*" >> "$FAKE_LOG"
[ "$1" = config ] || exit 95
printf '%b' "$FAKE_CONFIG"
"""
# Prints the verified payload for each digest in FAKE_SIGNED, and checks an
# identity regexp against FAKE_SIGNER as cosign would.
_FAKE_COSIGN = r"""#!/bin/sh
printf 'cosign %s\n' "$*" >> "$FAKE_LOG"
[ "${FAKE_COSIGN_EXIT:-0}" = 0 ] || exit "$FAKE_COSIGN_EXIT"
if [ "$2" = --certificate-identity-regexp ]; then
    printf '%s\n' "$FAKE_SIGNER" | grep -Eq -- "$3" || exit 1
fi
signed="${FAKE_SIGNED:-}"
case "$6" in
    *@sha256:*)
        [ "${FAKE_DIGEST_VERIFY_EXIT:-0}" = 0 ] || exit "$FAKE_DIGEST_VERIFY_EXIT"
        signed="${FAKE_SIGNED_BY_DIGEST-$signed}"
        ;;
esac
for digest in $signed; do
    printf '[{"critical":{"identity":{"docker-reference":"ghcr.io/meandrousshark/odograph"},'
    printf '"image":{"docker-manifest-digest":"%s"},"type":"cosign container image signature"}}]\n' "$digest"
done
exit 0
"""


def _tools(tmp_path: Path, *, cosign: bool = True, engines=("docker",)) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in engines:
        body = _FAKE_PODMAN_COMPOSE if name == "podman-compose" else _FAKE_ENGINE
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(0o755)
    if cosign:
        (bin_dir / "cosign").write_text(_FAKE_COSIGN)
        (bin_dir / "cosign").chmod(0o755)
    for tool in ("awk", "cat", "grep"):
        (bin_dir / tool).symlink_to(shutil.which(tool))
    return bin_dir


def _install(tmp_path: Path, image: str | None, files: dict[str, str] | None = None) -> Path:
    install = tmp_path / "install"
    install.mkdir()
    text = COMPOSE.read_text()
    if image is not None:
        text = text.replace(
            next(line for line in text.splitlines() if line.strip().startswith("image: ghcr.io/meandrousshark/odograph:")),
            f"    image: {image}",
        )
    (install / "compose.yaml").write_text(text)
    for name, content in (files or {}).items():
        (install / name).write_text(content)
    return install


def _run(tmp_path, image, *args, cosign=True, engines=("docker",), env=None, inspect=None, files=None):
    install = _install(tmp_path, image, files)
    return _run_in(tmp_path, install, *args, cosign=cosign, engines=engines, env=env, inspect=inspect)


def _run_in(tmp_path, install, *args, cosign=True, engines=("docker",), env=None, inspect=None):
    bin_dir = _tools(tmp_path, cosign=cosign, engines=engines)
    log = tmp_path / "log"
    log.touch()
    full_env = {
        "PATH": str(bin_dir),
        "FAKE_LOG": str(log),
        "FAKE_INSPECT": inspect if inspect is not None else f"{REPO}@{DIGEST}\\n",
        **(env or {}),
    }
    result = subprocess.run(
        [shutil.which("bash"), str(SCRIPT), *args],
        cwd=install, env=full_env, capture_output=True, text=True, timeout=30,
    )
    return result, log.read_text().splitlines()


def test_canonical_compose_app_never_pulls():
    app = yaml.safe_load(COMPOSE.read_text())["services"]["app"]

    assert app["pull_policy"] == "never"
    assert "build" not in app


def test_help_documents_usage_without_touching_anything(tmp_path):
    result, log = _run(tmp_path, None, "--help", cosign=False, engines=())

    assert result.returncode == 0
    assert "usage: scripts/verify_image.sh" in result.stderr
    assert log == []


def test_verifies_the_pulled_digest_with_the_exact_release_identity(tmp_path):
    result, log = _run(tmp_path, None)

    assert result.returncode == 0, result.stderr
    ref = yaml.safe_load(COMPOSE.read_text())["services"]["app"]["image"]
    version = ref.rsplit(":", 1)[1]
    assert log[0] == f"docker pull {ref}"
    assert log[1].startswith("docker image inspect")
    assert log[2] == (
        "cosign verify "
        f"--certificate-identity https://github.com/MeandrousShark/odograph/.github/workflows/release.yml@refs/tags/{version} "
        f"--certificate-oidc-issuer {ISSUER} {REPO}@{DIGEST}"
    )
    assert len(log) == 3
    assert f"verified: {REPO}@{DIGEST}" in result.stdout


def test_verifies_every_repository_digest_and_ignores_other_repositories(tmp_path):
    inspect = f"{REPO}@{DIGEST}\\nexample.test/other@{OTHER_DIGEST}\\n{REPO}@{OTHER_DIGEST}\\n"

    result, log = _run(tmp_path, f"{REPO}:v1.2.3", inspect=inspect)

    assert result.returncode == 0, result.stderr
    verified = [line.rsplit(" ", 1)[1] for line in log if line.startswith("cosign verify")]
    assert verified == [f"{REPO}@{DIGEST}", f"{REPO}@{OTHER_DIGEST}"]


def test_prerelease_tag_is_an_exact_release_tag(tmp_path):
    result, log = _run(tmp_path, f"{REPO}:v1.0.0-rc.1")

    assert result.returncode == 0, result.stderr
    assert "refs/tags/v1.0.0-rc.1 " in log[2]


@pytest.mark.parametrize(
    "image",
    [f"{REPO}:v1", f"{REPO}:v0.11", f"{REPO}:latest", f"{REPO}:1.2.3", f"{REPO}:v1.2.3.4", REPO],
)
def test_floating_or_missing_tags_are_refused_before_any_pull(tmp_path, image):
    result, log = _run(tmp_path, image)

    assert result.returncode != 0
    assert "exact release tag" in result.stderr
    assert log == []


@pytest.mark.parametrize(
    "image",
    ["example.test/odograph:v1.2.3", "ghcr.io/someone/odograph:v1.2.3", f"{REPO}-other@{DIGEST}"],
)
def test_other_image_repositories_are_refused(tmp_path, image):
    result, log = _run(tmp_path, image)

    assert result.returncode != 0
    assert "is not " + REPO in result.stderr
    assert log == []


def test_digest_pinned_image_requires_the_release_version(tmp_path):
    result, log = _run(tmp_path, f"{REPO}@{DIGEST}")

    assert result.returncode != 0
    assert "--version" in result.stderr
    assert log == []


def test_digest_pinned_image_is_verified_for_the_named_version_only(tmp_path):
    inspect = f"{REPO}@{OTHER_DIGEST}\\n{REPO}@{DIGEST}\\n"

    result, log = _run(tmp_path, f"{REPO}@{DIGEST}", "--version", "v1.2.3", inspect=inspect)

    assert result.returncode == 0, result.stderr
    verify = [line for line in log if line.startswith("cosign verify")]
    assert len(verify) == 1
    assert "refs/tags/v1.2.3 " in verify[0]
    assert verify[0].endswith(f"{REPO}@{DIGEST}")


def test_malformed_digest_and_mismatched_version_are_refused(tmp_path):
    result, log = _run(tmp_path, f"{REPO}@sha256:1234")
    assert result.returncode != 0 and log == []

    other = tmp_path / "second"
    other.mkdir()
    result, log = _run(other, f"{REPO}:v1.2.3", "--version", "v1.2.4")
    assert result.returncode != 0
    assert "does not match" in result.stderr
    assert log == []


def test_failed_signature_check_is_a_failure(tmp_path):
    result, _ = _run(tmp_path, f"{REPO}:v1.2.3", env={"FAKE_COSIGN_EXIT": "1"})

    assert result.returncode != 0
    assert "verification FAILED" in result.stderr
    assert "verified:" not in result.stdout


def test_pull_failure_and_missing_repository_digest_are_failures(tmp_path):
    result, log = _run(tmp_path, f"{REPO}:v1.2.3", env={"FAKE_PULL_EXIT": "1"})
    assert result.returncode != 0
    assert not any(line.startswith("cosign") for line in log)

    other = tmp_path / "second"
    other.mkdir()
    result, log = _run(other, f"{REPO}:v1.2.3", inspect="")
    assert result.returncode != 0
    assert "no " + REPO + " repository digest" in result.stderr
    assert not any(line.startswith("cosign") for line in log)


def test_missing_cosign_is_refused_before_any_pull(tmp_path):
    result, log = _run(tmp_path, f"{REPO}:v1.2.3", cosign=False)

    assert result.returncode != 0
    assert "cosign not found" in result.stderr
    assert log == []


def test_engine_falls_back_to_podman_and_can_be_overridden(tmp_path):
    result, log = _run(tmp_path, f"{REPO}:v1.2.3", engines=("podman",))
    assert result.returncode == 0, result.stderr
    assert log[0] == f"podman pull {REPO}:v1.2.3"

    other = tmp_path / "second"
    other.mkdir()
    result, log = _run(
        other, f"{REPO}:v1.2.3", engines=("docker", "podman"), env={"CONTAINER_RUNTIME": "podman"}
    )
    assert result.returncode == 0, result.stderr
    assert log[0] == f"podman pull {REPO}:v1.2.3"


def test_unknown_argument_is_a_usage_error(tmp_path):
    result, log = _run(tmp_path, None, "--bogus")

    assert result.returncode == 2
    assert log == []


@pytest.mark.parametrize("name", ["verify_image.sh", "upgrade_check.sh", "rehearse_upgrade.sh"])
def test_scripts_pass_shellcheck(name):
    if not shutil.which("shellcheck"):
        pytest.skip("shellcheck is not installed")

    result = subprocess.run(
        ["shellcheck", str(ROOT / "scripts" / name)], capture_output=True, text=True
    )

    assert result.returncode == 0, result.stdout
    assert os.access(ROOT / "scripts" / name, os.X_OK)


def test_tag_plus_digest_reference_is_refused_with_an_accurate_message(tmp_path):
    result, log = _run(tmp_path, f"{REPO}:v1.2.3@{DIGEST}")

    assert result.returncode != 0
    assert "either a tag or a digest" in result.stderr
    assert log == []


def test_inspect_failure_is_a_failure(tmp_path):
    result, log = _run(tmp_path, f"{REPO}:v1.2.3", env={"FAKE_INSPECT_EXIT": "1"})

    assert result.returncode != 0
    assert "could not inspect" in result.stderr
    assert not any(line.startswith("cosign") for line in log)


# --- overrides ---------------------------------------------------------------

TAG = f"{REPO}:v1.2.3"
ENV_FILE = {".env": "POSTGRES_PASSWORD=x\n"}


def _docker_config(image: str, *, build: bool = False, quote: str = "") -> str:
    """Full `config` output as Docker Compose prints it: build before image."""
    lines = ["name: install", "services:", "  app:"]
    if build:
        lines += ["    build:", "      context: /srv/install", "      dockerfile: Dockerfile"]
    lines += [
        "    depends_on:",
        "      db:",
        "        condition: service_healthy",
        f"    image: {quote}{image}{quote}",
        "    ports:",
        "      - mode: ingress",
        "        target: 8000",
        "  db:",
        "    image: ghcr.io/meandrousshark/odograph-postgis@sha256:" + "c" * 64,
        "volumes:",
        "  dbdata:",
        "    name: install_dbdata",
    ]
    return "\\n".join(lines) + "\\n"


def _podman_config(image: str, *, build: bool = False) -> str:
    """podman-compose 1.3.0 sorts keys; its build has no dockerfile."""
    lines = ["services:", "  app:"]
    if build:
        lines += ["    build:", "      context: /srv/install"]
    lines += [
        "    env_file:",
        "    - .env",
        f"    image: {image}",
        "    ports:",
        "    - 127.0.0.1:8077:8000",
        "  db:",
        "    image: ghcr.io/meandrousshark/odograph-postgis@sha256:" + "c" * 64,
        "volumes:",
        "  dbdata: {}",
    ]
    return "\\n".join(lines) + "\\n"


@pytest.mark.parametrize("override", ["compose.override.yaml", "compose.override.yml",
                                      "docker-compose.override.yaml", "docker-compose.override.yml"])
def test_override_that_changes_the_image_is_refused_before_any_pull(tmp_path, override):
    files = {override: "services:\n  app:\n    image: example.test/other:v1.2.3\n", **ENV_FILE}

    result, log = _run(tmp_path, TAG, files=files,
                       env={"FAKE_CONFIG": _docker_config("example.test/other:v1.2.3")})

    assert result.returncode != 0
    assert "override replaces the app image" in result.stderr
    assert "example.test/other:v1.2.3" in result.stderr
    assert log == ["docker compose version", "docker compose config"]


@pytest.mark.parametrize("render", [_docker_config, _podman_config])
def test_override_that_adds_a_build_is_refused(tmp_path, render):
    files = {"compose.override.yaml": "services:\n  app:\n    build: .\n", **ENV_FILE}
    engines = ("docker",) if render is _docker_config else ("docker", "podman-compose")
    env = {"FAKE_CONFIG": render(TAG, build=True)}
    if render is _podman_config:
        env["COMPOSE_CMD"] = "podman-compose"

    result, log = _run(tmp_path, TAG, files=files, engines=engines, env=env)

    assert result.returncode != 0
    assert "builds the app image" in result.stderr
    assert not any(line.startswith(("docker pull", "cosign")) for line in log)


@pytest.mark.parametrize("render", [_docker_config, _podman_config])
def test_override_that_keeps_the_verified_image_passes(tmp_path, render):
    files = {"compose.override.yaml": "services:\n  app:\n    mem_limit: 1g\n", **ENV_FILE}

    result, log = _run(tmp_path, TAG, files=files, env={"FAKE_CONFIG": render(TAG)})

    assert result.returncode == 0, result.stderr
    assert log[:3] == ["docker compose version", "docker compose config", f"docker pull {TAG}"]
    assert f"verified: {REPO}@{DIGEST}" in result.stdout


def test_quoted_image_in_rendered_config_is_read(tmp_path):
    files = {"compose.override.yaml": "services: {}\n", **ENV_FILE}

    result, _ = _run(tmp_path, TAG, files=files, env={"FAKE_CONFIG": _docker_config(TAG, quote="'")})

    assert result.returncode == 0, result.stderr


def test_compose_file_setting_counts_as_an_override(tmp_path):
    result, log = _run(tmp_path, TAG, files=ENV_FILE, env={
        "COMPOSE_FILE": "compose.yaml:extra.yaml",
        "FAKE_CONFIG": _docker_config(f"{REPO}:v1.2.4"),
    })

    assert result.returncode != 0
    assert "override replaces the app image" in result.stderr
    assert "docker compose config" in log
    assert not any(line.startswith("docker pull") for line in log)


def test_override_without_env_file_says_so_before_anything_runs(tmp_path):
    files = {"compose.override.yaml": "services: {}\n"}

    result, log = _run(tmp_path, TAG, files=files, env={"FAKE_CONFIG": _docker_config(TAG)})

    assert result.returncode != 0
    assert ".env" in result.stderr and "missing" in result.stderr
    assert log == []


def test_failed_config_and_missing_app_image_are_refused(tmp_path):
    files = {"compose.override.yaml": "services: {}\n", **ENV_FILE}
    result, log = _run(tmp_path, TAG, files=files, env={"FAKE_CONFIG": "", "FAKE_CONFIG_EXIT": "1"})
    assert result.returncode != 0
    assert "config failed" in result.stderr
    assert not any(line.startswith("docker pull") for line in log)

    other = tmp_path / "second"
    other.mkdir()
    no_app = "services:\\n  db:\\n    image: example.test/db:1\\n  application:\\n    image: " + TAG + "\\n"
    result, log = _run(other, TAG, files=files, env={"FAKE_CONFIG": no_app})
    assert result.returncode != 0
    assert "could not read the app image" in result.stderr
    assert not any(line.startswith("docker pull") for line in log)


# --- --track v1 ------------------------------------------------------------

V1 = f"{REPO}:v1"
V1_OVERRIDE = {"compose.override.yaml": f"services:\n  app:\n    image: {V1}\n    pull_policy: missing\n", **ENV_FILE}
SIGNER = "https://github.com/MeandrousShark/odograph/.github/workflows/release.yml@refs/tags/"


def _track(tmp_path, *, signer="v1.7.0", signed=DIGEST, files=None, env=None, image=None):
    full_env = {"FAKE_CONFIG": _docker_config(V1), "FAKE_SIGNER": SIGNER + signer, "FAKE_SIGNED": signed}
    full_env.update(env or {})
    return _run(tmp_path, image or f"{REPO}@{DIGEST.replace('a', 'd')}", "--track", "v1",
                files=V1_OVERRIDE if files is None else files, env=full_env)


def _track_regexp() -> str:
    text = SCRIPT.read_text()
    [value] = re.findall(r"--certificate-identity-regexp '([^']+)'", text)
    return value


def test_track_v1_verifies_the_digest_before_pulling_and_then_moves_the_tag(tmp_path):
    result, log = _track(tmp_path)

    assert result.returncode == 0, result.stderr
    regexp = _track_regexp()
    assert log == [
        "docker compose version",
        "docker compose config",
        f"cosign verify --certificate-identity-regexp {regexp} --certificate-oidc-issuer {ISSUER} {V1}",
        f"cosign verify --certificate-identity-regexp {regexp} --certificate-oidc-issuer {ISSUER} {REPO}@{DIGEST}",
        f"docker pull {REPO}@{DIGEST}",
        f"docker tag {REPO}@{DIGEST} {V1}",
    ]
    assert f"verified: {REPO}@{DIGEST}" in result.stdout
    assert f"local {V1} now points at {REPO}@{DIGEST}" in result.stdout


def test_track_v1_identity_regexp_is_literal_and_anchored_to_the_release_workflow():
    assert _track_regexp() == (
        r"^https://github\.com/MeandrousShark/odograph/\.github/workflows/release\.yml"
        r"@refs/tags/v1\.[0-9]+\.[0-9]+$"
    )


@pytest.mark.parametrize("signer", ["v1.0.0", "v1.7.0", "v1.12.30"])
def test_track_v1_accepts_a_stable_v1_release_identity(tmp_path, signer):
    result, _ = _track(tmp_path, signer=signer)

    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("signer", ["v1.8.0-rc.1", "v2.0.0", "v1", "v1.7", "v11.0.0"])
def test_track_v1_refuses_other_identities_and_neither_pulls_nor_tags(tmp_path, signer):
    result, log = _track(tmp_path, signer=signer)

    assert result.returncode != 0
    assert "verification FAILED" in result.stderr
    assert "local v1 tag is unchanged" in result.stderr
    assert not any(line.startswith(("docker pull", "docker tag")) for line in log)


def test_track_v1_refuses_an_identity_from_another_workflow_or_repository(tmp_path):
    for index, signer in enumerate([
        "https://github.com/MeandrousShark/odograph/.github/workflows/other.yml@refs/tags/v1.7.0",
        "https://github.com/someone/odograph/.github/workflows/release.yml@refs/tags/v1.7.0",
    ]):
        base = tmp_path / str(index)
        base.mkdir()
        result, log = _track(base, env={"FAKE_SIGNER": signer})
        assert result.returncode != 0
        assert not any(line.startswith(("docker pull", "docker tag")) for line in log)


def test_track_v1_failed_verification_neither_pulls_nor_tags(tmp_path):
    result, log = _track(tmp_path, env={"FAKE_COSIGN_EXIT": "1"})

    assert result.returncode != 0
    assert "nothing was pulled" in result.stderr
    assert not any(line.startswith(("docker pull", "docker tag")) for line in log)


@pytest.mark.parametrize("signed", ["", f"{DIGEST} {OTHER_DIGEST}"])
def test_track_v1_requires_exactly_one_signed_digest(tmp_path, signed):
    result, log = _track(tmp_path, signed=signed)

    assert result.returncode != 0
    assert "exactly one signed digest" in result.stderr
    assert not any(line.startswith(("docker pull", "docker tag")) for line in log)


def test_track_v1_failed_pull_leaves_the_local_tag(tmp_path):
    result, log = _track(tmp_path, env={"FAKE_PULL_EXIT": "1"})

    assert result.returncode != 0
    assert "local v1 tag is unchanged" in result.stderr
    assert not any(line.startswith("docker tag") for line in log)


def test_track_v1_refuses_when_compose_would_not_run_v1(tmp_path):
    result, log = _track(tmp_path, files={})
    assert result.returncode != 0
    assert f"not {V1}" in result.stderr
    assert log == []

    other = tmp_path / "second"
    other.mkdir()
    result, log = _track(other, env={"FAKE_CONFIG": _docker_config(TAG)})
    assert result.returncode != 0
    assert "override replaces the app image" in result.stderr
    assert not any(line.startswith(("cosign", "docker pull", "docker tag")) for line in log)

    third = tmp_path / "third"
    third.mkdir()
    result, log = _track(third, env={"FAKE_CONFIG": _docker_config(V1, build=True)})
    assert result.returncode != 0
    assert "builds the app image" in result.stderr
    assert not any(line.startswith(("cosign", "docker pull", "docker tag")) for line in log)


@pytest.mark.parametrize("args", [["--track", "v2"], ["--track", "v1", "--version", "v1.2.3"], ["--track"]])
def test_track_argument_errors_are_usage_errors(tmp_path, args):
    result, log = _run(tmp_path, None, *args)

    assert result.returncode == 2
    assert log == []


def test_compose_file_set_in_env_file_counts_as_an_override(tmp_path):
    env_file = {".env": "POSTGRES_PASSWORD=x\nCOMPOSE_FILE=compose.yaml:extra.yaml\n"}
    result, log = _run(tmp_path, TAG, files=env_file,
                       env={"FAKE_CONFIG": _docker_config(f"{REPO}:v1.2.4")})
    assert result.returncode != 0
    assert "override replaces the app image" in result.stderr
    assert "docker compose config" in log
    assert not any(line.startswith(("docker pull", "cosign")) for line in log)

    other = tmp_path / "second"
    other.mkdir()
    result, log = _run(other, TAG, files=env_file, env={"FAKE_CONFIG": _docker_config(TAG, build=True)})
    assert result.returncode != 0
    assert "builds the app image" in result.stderr
    assert not any(line.startswith(("docker pull", "cosign")) for line in log)


def test_commented_compose_file_in_env_file_is_not_an_override(tmp_path):
    env_file = {".env": "POSTGRES_PASSWORD=x\n# COMPOSE_FILE=compose.yaml:extra.yaml\n"}

    result, log = _run(tmp_path, TAG, files=env_file,
                       env={"FAKE_CONFIG": _docker_config(f"{REPO}:v1.2.4")})

    assert result.returncode == 0, result.stderr
    assert not any("compose" in line for line in log)
    assert log[0] == f"docker pull {TAG}"


def _tricky_docker_config(image: str) -> str:
    return "\n".join([
        "name: install",
        "services:",
        "  aaa:",
        "    build:",
        "      context: /srv/other",
        "    image: example.test/aaa:1",
        "  app:",
        "    # image: example.test/evil:1",
        "    # build: .",
        "    depends_on:",
        "      db:",
        "        condition: service_healthy",
        f"    image: {image}",
        "    labels:",
        "      build: 'yes'",
        "      image: example.test/evil:1",
        "    x-meta:",
        "      - image: example.test/evil:2",
        "        build: .",
        "  db:",
        "    image: ghcr.io/meandrousshark/odograph-postgis@sha256:" + "c" * 64,
        "  zzz:",
        "    build:",
        "      context: /srv/zzz",
        "    image: example.test/zzz:1",
    ]) + "\n"


def _tricky_podman_config(image: str) -> str:
    return "\n".join([
        "services:",
        "  aaa:",
        "    build:",
        "      context: /srv/other",
        "    image: example.test/aaa:1",
        "  app:",
        "    # build: .",
        "    env_file:",
        "    - .env",
        "    # image: example.test/evil:1",
        f"    image: {image}",
        "    labels:",
        "      build: 'yes'",
        "      image: example.test/evil:1",
        "    x-meta:",
        "    - build: .",
        "      image: example.test/evil:2",
        "  db:",
        "    image: ghcr.io/meandrousshark/odograph-postgis@sha256:" + "c" * 64,
        "  zzz:",
        "    build:",
        "      context: /srv/zzz",
        "volumes:",
        "  dbdata: {}",
    ]) + "\n"


@pytest.mark.parametrize("render", [_tricky_docker_config, _tricky_podman_config])
def test_rendered_app_reads_only_the_app_service_own_keys(tmp_path, render):
    files = {"compose.override.yaml": "services: {}\n", **ENV_FILE}

    result, log = _run(tmp_path, TAG, files=files, env={"FAKE_CONFIG": render(TAG)})
    assert result.returncode == 0, result.stderr
    assert f"docker pull {TAG}" in log

    other = tmp_path / "second"
    other.mkdir()
    result, log = _run(other, TAG, files=files, env={"FAKE_CONFIG": render(f"{REPO}:v1.2.4")})
    assert result.returncode != 0
    assert f"Compose will run '{REPO}:v1.2.4'" in result.stderr
    assert not any(line.startswith("docker pull") for line in log)


@pytest.mark.parametrize(
    "env",
    [{"FAKE_DIGEST_VERIFY_EXIT": "1"}, {"FAKE_SIGNED_BY_DIGEST": OTHER_DIGEST}, {"FAKE_SIGNED_BY_DIGEST": ""}],
)
def test_track_v1_failed_verification_by_digest_neither_pulls_nor_tags(tmp_path, env):
    result, log = _track(tmp_path, env=env)

    assert result.returncode != 0
    assert "local v1 tag is unchanged" in result.stderr
    assert sum(line.startswith("cosign verify") for line in log) == 2
    assert not any(line.startswith(("docker pull", "docker tag")) for line in log)


def test_empty_track_value_is_a_usage_error(tmp_path):
    result, log = _run(tmp_path, None, "--track", "")

    assert result.returncode == 2
    assert "accepts only v1" in result.stderr
    assert log == []


# --- which Compose files a frontend may pick up ------------------------------

OTHER_COMPOSE_FILES = [
    "compose.yml", "docker-compose.yaml", "docker-compose.yml",
    "podman-compose.yaml", "podman-compose.yml",
    "container-compose.yaml", "container-compose.yml",
    "container-compose.override.yaml", "container-compose.override.yml",
]


def _run_beside(tmp_path, name, *, link=False, env_file=None, env=None):
    """Run the verifier with one more default Compose file beside compose.yaml."""
    install = _install(tmp_path, TAG, {} if env_file is None else {".env": env_file})
    if link:
        # A dangling link is refused as well; its target may appear later.
        (install / name).symlink_to("elsewhere.yaml")
    else:
        (install / name).write_text("services: {}\n")
    return _run_in(tmp_path, install, env=env)


def _assert_other_file_refused(result, log, name):
    assert result.returncode == 1
    assert f"{name} is beside compose.yaml" in result.stderr
    assert "Remove it, or export COMPOSE_FILE" in result.stderr
    assert log == []


@pytest.mark.parametrize("link", [False, True], ids=["file", "symlink"])
@pytest.mark.parametrize("name", OTHER_COMPOSE_FILES)
def test_another_default_compose_file_is_refused(tmp_path, name, link):
    for index, (env_file, env) in enumerate([
        (None, {}),
        (None, {"COMPOSE_FILE": ""}),
        # podman-compose picks its files before it reads .env.
        ("COMPOSE_FILE=compose.yaml\n", {}),
    ]):
        case = tmp_path / str(index)
        case.mkdir()
        _assert_other_file_refused(*_run_beside(case, name, link=link, env_file=env_file, env=env), name)


@pytest.mark.parametrize("name", OTHER_COMPOSE_FILES)
def test_a_file_beside_the_exported_compose_files_is_not_refused(tmp_path, name):
    result, log = _run_beside(tmp_path, name, env_file="POSTGRES_PASSWORD=x\n", env={
        "COMPOSE_FILE": "compose.yaml", "FAKE_CONFIG": _docker_config(TAG),
    })

    assert result.returncode == 0, result.stderr
    assert "docker compose config" in log


def test_track_v1_refuses_another_default_compose_file(tmp_path):
    result, log = _track(tmp_path, files={**V1_OVERRIDE, "podman-compose.yml": "services: {}\n"})

    _assert_other_file_refused(result, log, "podman-compose.yml")


def test_a_project_directory_elsewhere_is_refused(tmp_path):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "compose.yaml").write_text(COMPOSE.read_text())

    result, log = _run(tmp_path, TAG, env={"COMPOSE_PROJECT_DIR": str(elsewhere), "COMPOSE_FILE": "compose.yaml"})

    assert result.returncode == 1
    assert f"COMPOSE_PROJECT_DIR names another directory ({elsewhere})" in result.stderr
    assert log == []


@pytest.mark.parametrize("value", ["", ".", "../install", "{tmp}/link", "/nonexistent"])
def test_a_project_directory_that_is_this_one_or_none_is_accepted(tmp_path, value):
    (tmp_path / "link").symlink_to("install")

    result, _ = _run(tmp_path, TAG, env={"COMPOSE_PROJECT_DIR": value.format(tmp=tmp_path)})

    assert result.returncode == 0, result.stderr


def test_compose_env_files_setting_counts_as_an_override(tmp_path):
    env = {"COMPOSE_ENV_FILES": "other.env", "FAKE_CONFIG": _docker_config(f"{REPO}:v1.2.4")}
    result, log = _run(tmp_path, TAG, files=ENV_FILE, env=env)
    assert result.returncode == 1
    assert "override replaces the app image" in result.stderr
    assert "docker compose config" in log
    assert not any(line.startswith("docker pull") for line in log)

    other = tmp_path / "second"
    other.mkdir()
    result, log = _run(other, TAG, env=env)
    assert result.returncode == 1
    assert ".env, which is missing" in result.stderr
    assert log == []


# --- pull_policy -------------------------------------------------------------


def _policy_config(render, policy: str | None) -> str:
    line = "" if policy is None else f"    pull_policy: {policy}\\n"
    return render(TAG).replace(f"    image: {TAG}\\n", f"    image: {TAG}\\n{line}")


@pytest.mark.parametrize("render", [_docker_config, _podman_config])
@pytest.mark.parametrize("policy", [None, "never", "missing", '"missing"'])
def test_a_rendered_pull_policy_that_keeps_the_image_passes(tmp_path, render, policy):
    files = {"compose.override.yaml": "services: {}\n", **ENV_FILE}

    result, _ = _run(tmp_path, TAG, files=files, env={"FAKE_CONFIG": _policy_config(render, policy)})

    assert result.returncode == 0, result.stderr


REFUSED_POLICIES = ["always", "'always'", "build", "daily", "if_not_present", "null", ""]


@pytest.mark.parametrize("render", [_docker_config, _podman_config])
@pytest.mark.parametrize("policy", REFUSED_POLICIES)
def test_any_other_rendered_pull_policy_is_refused(tmp_path, render, policy):
    files = {"compose.override.yaml": "services: {}\n", **ENV_FILE}

    result, log = _run(tmp_path, TAG, files=files, env={"FAKE_CONFIG": _policy_config(render, policy)})

    assert result.returncode == 1
    assert f"pull_policy '{policy.strip(chr(39))}'" in result.stderr
    assert not any(line.startswith(("docker pull", "cosign")) for line in log)


def _with_policy(tmp_path, line: str | None):
    install = _install(tmp_path, TAG)
    text = (install / "compose.yaml").read_text()
    assert text.count("    pull_policy: never\n") == 1
    (install / "compose.yaml").write_text(
        text.replace("    pull_policy: never\n", "" if line is None else f"    {line}\n"))
    return _run_in(tmp_path, install)


@pytest.mark.parametrize("line", [None, "pull_policy: missing", 'pull_policy: "never"  # as shipped'])
def test_compose_yaml_pull_policy_that_keeps_the_image_passes_without_an_override(tmp_path, line):
    result, log = _with_policy(tmp_path, line)

    assert result.returncode == 0, result.stderr
    assert log[0] == f"docker pull {TAG}"


@pytest.mark.parametrize("line", [
    *[f"pull_policy: {policy}" for policy in REFUSED_POLICIES],
    "pull_policy: always  # keep fresh", "pull_policy : always", '"pull_policy": always',
])
def test_any_other_compose_yaml_pull_policy_is_refused_without_an_override(tmp_path, line):
    result, log = _with_policy(tmp_path, line)

    assert result.returncode == 1
    assert "the app service has pull_policy" in result.stderr
    assert log == []


@pytest.mark.parametrize("policy", ["never", "always"])
@pytest.mark.parametrize("line", ["services:  # both of them", "services: ", '"services":', "'services':  # quoted"])
def test_other_spellings_of_the_services_key_are_read_without_an_override(tmp_path, line, policy):
    install = _install(tmp_path, TAG)
    compose = install / "compose.yaml"
    text = compose.read_text()
    assert text.startswith("services:\n") and text.count("pull_policy: never") == 1
    text = text.replace("services:\n", f"{line}\n", 1).replace("pull_policy: never", f"pull_policy: {policy}")
    compose.write_text(text)

    result, _ = _run_in(tmp_path, install)

    if policy == "never":
        assert result.returncode == 0, result.stderr
    else:
        assert result.returncode == 1
        assert "the app service has pull_policy 'always'" in result.stderr


INHERITING_LINES = ["<<: *shared", '"<<": *shared', "'<<' : [*shared]", "extends: base", "extends:", '"extends": {service: base}']


@pytest.mark.parametrize("line", INHERITING_LINES)
def test_inherited_app_settings_are_refused_without_an_override(tmp_path, line):
    result, log = _with_policy(tmp_path, line)

    assert result.returncode == 1
    assert "takes settings from elsewhere" in result.stderr
    assert log == []


def test_inherited_settings_of_another_service_are_not_refused(tmp_path):
    install = _install(tmp_path, TAG)
    compose = install / "compose.yaml"
    text = compose.read_text()
    assert text.count("\n  db:\n") == 1
    compose.write_text(text.replace("\n  db:\n", "\n  db:\n    <<: *shared\n"))

    result, _ = _run_in(tmp_path, install)

    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("policy", ["never", "always"])
def test_inherited_app_settings_are_left_to_compose_with_an_override(tmp_path, policy):
    install = _install(tmp_path, TAG, {"compose.override.yaml": "services: {}\n", **ENV_FILE})
    compose = install / "compose.yaml"
    compose.write_text(compose.read_text().replace("    pull_policy: never\n", "    <<: *shared\n"))

    result, _ = _run_in(tmp_path, install, env={"FAKE_CONFIG": _policy_config(_docker_config, policy)})

    if policy == "never":
        assert result.returncode == 0, result.stderr
    else:
        assert result.returncode == 1
        assert "pull_policy 'always'" in result.stderr


@pytest.mark.parametrize("render", [_docker_config, _podman_config])
@pytest.mark.parametrize("line", ["    extends:\\n      service: base", "    <<:\\n      pull_policy: always"])
def test_unresolved_inheritance_in_the_rendered_config_is_refused(tmp_path, render, line):
    """podman-compose prints `extends` as it stands and applies it only later."""
    config = render(TAG).replace("  app:\\n", f"  app:\\n{line}\\n")
    assert config != render(TAG)

    result, log = _run(tmp_path, TAG, files={"compose.override.yaml": "services: {}\n", **ENV_FILE},
                       env={"FAKE_CONFIG": config})

    assert result.returncode == 1
    assert "docker compose config does not resolve them" in result.stderr
    assert not any(line.startswith(("docker pull", "cosign")) for line in log)


def test_inheritance_of_another_service_in_the_rendered_config_is_not_refused(tmp_path):
    config = _podman_config(TAG).replace("  db:\\n", "  db:\\n    extends:\\n      service: base\\n")

    result, _ = _run(tmp_path, TAG, files={"compose.override.yaml": "services: {}\n", **ENV_FILE},
                     env={"FAKE_CONFIG": config})

    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(("engines", "runtime", "asked"), [
    (("docker", "podman", "podman-compose"), None, "docker compose"),
    (("docker", "podman", "podman-compose"), "docker", "docker compose"),
    (("docker", "podman", "podman-compose"), "podman", "podman-compose"),
    (("podman", "podman-compose"), None, "podman-compose"),
])
def test_compose_is_asked_through_the_frontend_of_the_engine(tmp_path, engines, runtime, asked):
    env = {"FAKE_CONFIG": _docker_config(TAG), **({"CONTAINER_RUNTIME": runtime} if runtime else {})}

    result, log = _run(tmp_path, TAG, engines=engines, env=env,
                       files={"compose.override.yaml": "services: {}\n", **ENV_FILE})

    assert result.returncode == 0, result.stderr
    assert [line for line in log if line.endswith(" config")] == [f"{asked} config"]


@pytest.mark.parametrize(("engines", "env", "message"), [
    (("docker", "podman"), {"CONTAINER_RUNTIME": "podman"}, "podman-compose not found on PATH"),
    (("podman", "podman-compose", "nerdctl"), {"CONTAINER_RUNTIME": "nerdctl"}, "no Compose command is known for nerdctl"),
    (("docker", "podman-compose"), {"FAKE_COMPOSE_VERSION_EXIT": "1"}, "'docker compose' does not work"),
])
def test_a_missing_frontend_is_not_replaced_by_the_other_one(tmp_path, engines, env, message):
    result, log = _run(tmp_path, TAG, engines=engines, env={"FAKE_CONFIG": _docker_config(TAG), **env},
                       files={"compose.override.yaml": "services: {}\n", **ENV_FILE})

    assert result.returncode == 1
    assert message in result.stderr
    assert "set COMPOSE_CMD to the command you start the app with" in result.stderr
    assert not any(line.endswith(" config") or " pull " in line for line in log)


@pytest.mark.parametrize(("version", "env", "refused"), [
    ("Docker version 29.1.0, build abc", {"COMPOSE_CMD": "podman-compose"}, True),
    ("Docker version 29.1.0, build abc", {"COMPOSE_CMD": "podman-compose", "CONTAINER_RUNTIME": "docker"}, True),
    ("Docker version 29.1.0, build abc", {"COMPOSE_CMD": "docker compose"}, False),
    ("Docker version 29.1.0, build abc", {}, False),
    # The podman-docker package installs Podman as `docker`.
    ("podman version 5.4.0", {"COMPOSE_CMD": "podman-compose"}, False),
    ("podman version 5.4.0", {"COMPOSE_CMD": "podman-compose", "CONTAINER_RUNTIME": "podman"}, False),
    # Docker Compose can drive Podman through its socket.
    ("podman version 5.4.0", {"COMPOSE_CMD": "docker compose", "CONTAINER_RUNTIME": "podman"}, False),
])
def test_podman_compose_with_the_docker_engine_is_refused(tmp_path, version, env, refused):
    result, log = _run(tmp_path, TAG, engines=("docker", "podman", "podman-compose"),
                       env={"FAKE_VERSION": version, **env})

    if refused:
        assert result.returncode == 1
        assert "COMPOSE_CMD=podman-compose" in result.stderr and "CONTAINER_RUNTIME=podman" in result.stderr
        assert log == ["docker --version"]
    else:
        assert result.returncode == 0, result.stderr


# --- compose.yaml read without an override -----------------------------------


def _run_compose_text(tmp_path, text: str, *args):
    install = _install(tmp_path, TAG)
    (install / "compose.yaml").write_bytes(text.encode())
    return _run_in(tmp_path, install, *args)


_APP = f"services:\n  app:\n    image: {TAG}\n"

# Each is a file that a Compose frontend reads in another way than its lines
# suggest, or that a line-by-line read could take for something else.
UNCLEAR = {
    "second app": _APP + "  app:\n    image: example.test/evil:1\n",
    "second app, quoted": _APP + '  "app":\n    image: example.test/evil:1\n',
    "second services": _APP + "services:\n  app:\n    image: example.test/evil:1\n",
    "second services, flow": _APP + '"services" : {app: {image: "example.test/evil:1"}}\n',
    "second image": _APP + "    image: example.test/evil:1\n",
    "second pull_policy": _APP + "    pull_policy: never\n    'pull_policy': always\n",
    "explicit key": _APP + "    ? pull_policy\n    : always\n",
    "escaped key": _APP + '    "pull\\u005fpolicy": always\n',
    "tagged key": _APP + "    !!str pull_policy: always\n",
    "anchored key": _APP + "    &key pull_policy: always\n",
    "second document": _APP + "---\nservices:\n  app:\n    image: example.test/evil:1\n",
    "document end": _APP + "...\n",
    "include": "include:\n  - other.yaml\n" + _APP,
    "merge at the top level": "<<: {services: {app: {pull_policy: always}}}\n" + _APP,
    "merge among the services": _APP + "  <<: *shared\n",
    "flow services": f'services: {{app: {{image: "{TAG}", pull_policy: always}}}}\n',
    "flow app": f'services:\n  app: {{image: "{TAG}", pull_policy: always}}\n',
    "aliased app": _APP.replace("app:", "app: &app"),
    "continued image": _APP + "      -evil\n",
    "image inside a quoted value":
        f'services:\n  app:\n    x-note: "text\n    image: {TAG}\n    "\n    image: example.test/evil:1\n',
    "services inside a quoted value": f"x-note: '\n{_APP}'\nservices:\n  app:\n    image: example.test/evil:1\n",
    "key inside a flow value": _APP + '    x-note: [a "x, "]\n    pull_policy: never\n    "]\n',
    "tab": _APP + "    pull_policy:\talways\n",
    "carriage return": _APP + "    # note\r    pull_policy: always\n",
    "next line": _APP + "    # note\u0085    pull_policy: always\n",
    "line separator": _APP + "    # note\u2028    pull_policy: always\n",
    "indented root": "  x-note: 1\n" + _APP,
    "form feed in a comment": _APP + "    # a\fb\n",
    "control character in a block scalar": _APP + "    x-note: |\n      a\x07b\n",
    "C1 control character": _APP + "    # a\u0090b\n",
    "profiles": _APP + "    profiles: [extra]\n",
    "anchored image": _APP.replace("image: ", "image: &image "),
    "tagged image": _APP.replace("image: ", "image: !!str "),
    "interpolated image": _APP.replace(TAG, "${IMAGE:-" + TAG + "}"),
    "image in a block scalar": _APP.replace(f"image: {TAG}", f"image: |-\n      {TAG}"),
    "image as a list": _APP.replace(TAG, f"[{TAG}]"),
    "aliased pull_policy": _APP + "    pull_policy: *policy\n",
    "escaped pull_policy": _APP + '    pull_policy: "\\x6eever"\n',
    "comment sign inside quotes": _APP + '    pull_policy: "never # x"\n',
    "no app": f"services:\n  web:\n    image: {TAG}\n",
}


@pytest.mark.parametrize("text", UNCLEAR.values(), ids=UNCLEAR.keys())
def test_a_compose_yaml_that_cannot_be_read_with_certainty_is_refused(tmp_path, text):
    result, log = _run_compose_text(tmp_path, text)

    assert result.returncode == 1
    assert "cannot tell for certain what compose.yaml runs" in result.stderr
    assert log == []


def test_a_compose_yaml_that_builds_the_app_is_refused(tmp_path):
    result, log = _run_compose_text(tmp_path, _APP + "    build: .\n")

    assert result.returncode == 1
    assert "builds the app image" in result.stderr
    assert log == []


CLEAR = {
    "app with a comment": _APP.replace("app:", "app:  # the web app"),
    "app with a trailing space": _APP.replace("app:", "app: "),
    "quoted keys and image": f"---\n'services':\n  \"app\" :\n    'image': \"{TAG}\"  # pinned\n",
    "wider indentation": f"services:\n    app:\n        image: {TAG}\n",
    "lookalikes in a block scalar": _APP + "    x-note: |\n      \"\n      image: other\n      \tx\n",
    "ordinary values": _APP + (
        "    labels: {note: \"a, b\", 'other': [x, 'it''s']}  # one line\n"
        "    ports:\n    - \"127.0.0.1:8077:8000\"\n    - target: 8000\n      mode: ingress\n"
        "    command: echo it's \"fine\"\n    x-note:\n      image: other\n      pull_policy: always\n"),
    "anchors elsewhere": "x-log: &log\n  driver: local\n" + _APP + "    logging: *log\n  db:\n    <<: *log\n",
    "accents in a comment": _APP + "    # caf\u00e9\n",
}


@pytest.mark.parametrize("text", CLEAR.values(), ids=CLEAR.keys())
def test_ordinary_compose_yaml_forms_are_read(tmp_path, text):
    result, log = _run_compose_text(tmp_path, text)

    assert result.returncode == 0, result.stderr
    assert log[0] == f"docker pull {TAG}"


def _release_tags() -> list[str]:
    tags = subprocess.run(["git", "tag", "--list", "v1.*"], cwd=ROOT, capture_output=True, text=True).stdout.split()
    return [tag for tag in tags if re.fullmatch(r"v1\.\d+\.\d+", tag)]


@pytest.mark.parametrize("tag", _release_tags() or [
    pytest.param("", marks=pytest.mark.skip(reason="this checkout has no release tags"))])
def test_every_released_compose_yaml_is_read(tmp_path, tag):
    text = subprocess.run(
        ["git", "show", f"{tag}:compose.yaml"], cwd=ROOT, capture_output=True, text=True, check=True).stdout

    result, log = _run_compose_text(tmp_path, text)

    assert result.returncode == 0, result.stderr
    assert log[0] == f"docker pull {REPO}:{tag}"


def test_the_minimal_release_asset_is_read(tmp_path):
    output = tmp_path / "asset.yaml"
    subprocess.run([
        sys.executable, str(ROOT / "scripts" / "render_try_compose.py"), "--mode", "install", "--image", REPO,
        "--digest", DIGEST, "--source", str(COMPOSE), "--output", str(output),
    ], check=True, capture_output=True)

    result, log = _run_compose_text(tmp_path, output.read_text(), "--version", "v1.2.3")

    assert result.returncode == 0, result.stderr
    assert log[0] == f"docker pull {REPO}@{DIGEST}"


# Docker Compose reads COMPOSE_FILE from each of these.
SELECTING_ENV_LINES = [
    "COMPOSE_FILE=custom.yaml", "COMPOSE_FILE: custom.yaml", "COMPOSE_FILE:custom.yaml",
    "COMPOSE_FILE = custom.yaml", "COMPOSE_FILE : custom.yaml", "   COMPOSE_FILE=custom.yaml",
    "\tCOMPOSE_FILE=custom.yaml", "export COMPOSE_FILE=custom.yaml", "export COMPOSE_FILE: custom.yaml",
    "export\tCOMPOSE_FILE=custom.yaml", 'COMPOSE_FILE="custom.yaml"', "COMPOSE_FILE: 'custom.yaml'",
    "COMPOSE_FILE=custom.yaml\r", "\ufeffCOMPOSE_FILE=custom.yaml", "\u00a0COMPOSE_FILE=custom.yaml",
    "\fCOMPOSE_FILE=custom.yaml", 'A="\n#"\rCOMPOSE_FILE=custom.yaml',
]


@pytest.mark.parametrize("line", SELECTING_ENV_LINES)
def test_every_env_file_form_that_selects_a_compose_file_is_an_override(tmp_path, line):
    install = _install(tmp_path, TAG)
    (install / ".env").write_bytes(f"POSTGRES_PASSWORD=x\n{line}\n".encode())

    result, log = _run_in(tmp_path, install, env={"FAKE_CONFIG": _docker_config(f"{REPO}:v1.2.4")})

    assert result.returncode == 1
    assert "override replaces the app image" in result.stderr
    assert log == ["docker compose version", "docker compose config"]


def test_a_minimal_installation_needs_only_compose_yaml(tmp_path):
    install = _install(tmp_path, f"{REPO}@{DIGEST}")
    compose = install / "compose.yaml"
    # The released compose.yaml carries no pull_policy.
    compose.write_text(compose.read_text().replace("    pull_policy: never\n", ""))
    assert [path.name for path in install.iterdir()] == ["compose.yaml"]

    result, log = _run_in(tmp_path, install, "--version", "v1.2.3")

    assert result.returncode == 0, result.stderr
    assert not any("compose" in line for line in log)
