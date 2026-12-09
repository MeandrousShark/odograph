from __future__ import annotations

import re
from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[1]


def _documented_environment_names() -> set[str]:
    text = (ROOT / "docs" / "configuration.md").read_text()
    return set(re.findall(r"`([A-Z][A-Z0-9_]*(?:<YEAR>)?)`", text))


def _application_environment_names() -> set[str]:
    text = (ROOT / "app" / "config.py").read_text()
    names = set(
        re.findall(r"os\.environ\.get\(\s*[\"']([A-Z][A-Z0-9_]*)", text)
    )
    names.update(
        re.findall(r"os\.environ\[\s*[\"']([A-Z][A-Z0-9_]*)", text)
    )
    names.update(re.findall(r"_f\(\s*[\"']([A-Z][A-Z0-9_]*)", text))
    return names


def test_configuration_reference_covers_every_runtime_and_compose_setting():
    documented = _documented_environment_names()
    required = _application_environment_names() | {
        "POSTGRES_PASSWORD",
        "OSRM_DATASET",
        "MILEAGE_RATE_<YEAR>",
        "ADMIN_TOKEN",
    }

    assert required - documented == set()


def test_env_example_is_only_the_runnable_baseline():
    active = {
        line.split("=", 1)[0]
        for line in (ROOT / ".env.example").read_text().splitlines()
        if line and not line.startswith("#")
    }

    assert active == {
        "POSTGRES_PASSWORD",
        "INGEST_PASSWORD",
        "SESSION_SECRET",
        "INITIAL_ADMIN_SIGNUP",
        "DISPLAY_TZ",
        "FORWARDED_ALLOW_IPS",
    }


def test_image_command_reads_forwarded_trust_from_the_environment():
    # uvicorn and the app's rightmost X-Forwarded-For rule under `*` both read
    # FORWARDED_ALLOW_IPS from the environment, so the image must enable
    # --proxy-headers without overriding that setting on the command line.
    dockerfile = (ROOT / "Dockerfile").read_text()
    cmd = dockerfile.split("\nCMD ", 1)[1].split("\n\n", 1)[0]

    assert '"--proxy-headers"' in cmd
    assert "forwarded-allow-ips" not in cmd
    compose = yaml.safe_load((ROOT / "compose.yaml").read_text())
    assert compose["services"]["app"]["environment"]["FORWARDED_ALLOW_IPS"] == "${FORWARDED_ALLOW_IPS}"


def test_quickstart_separates_critical_path_from_post_install_operations():
    # Keep the first-use path short and ordered. Optional operations belong in
    # their own sections so an operator can reach a signed-in instance without
    # making backup or release-policy decisions first.
    readme = (ROOT / "README.md").read_text()
    critical = readme.split("## Quick start", 1)[1].split("## Connect your phone", 1)[0]
    clone = critical.index("git clone --branch vX.Y.Z --depth 1")
    generate_env = critical.index("scripts/generate_env.sh")
    signup_disabled = critical.index("INITIAL_ADMIN_SIGNUP=0")
    verify = critical.index("scripts/verify_image.sh")
    start = critical.index("docker compose up -d")
    create_admin = critical.index("python -m app.manage_account create-admin")
    https = critical.index("## Set up HTTPS")

    assert clone < generate_env < signup_disabled < verify < start < create_admin
    assert "git checkout vX.Y.Z" not in critical
    assert "docker compose up -d" in critical
    assert "podman-compose up -d" in critical
    assert "pull app" not in critical
    assert "/signup" in critical
    assert "ADMIN_TOKEN" not in critical
    assert "backup" not in critical.lower()
    assert "restore" not in critical.lower()
    assert "floating tag" not in critical.lower()
    assert "latest tag" not in critical.lower()
    assert create_admin < https

    post_install = readme.split("## Connect your phone", 1)[1].split(
        "## Password recovery", 1
    )[0]
    assert "Account Settings" in post_install
    assert "docs/owntracks.md" in post_install
    assert "docs/traccar.md" in post_install
    assert "backup_database.sh" in post_install
    assert "docs/security.md#hardening-checklist" in post_install
    assert "docs/configuration.md#external-services" in post_install


def test_install_and_upgrade_guides_verify_the_app_image_before_starting_it():
    # The checkout's compose.yaml never pulls the app image (pull_policy:
    # never), so each checkout guide must run the verification script before
    # `up`. The minimal guide uses the digest-pinned release asset instead and
    # must say plainly that it skips the signature check.
    for relative in ("README.md", "docs/install-compose.md", "docs/upgrading.md", "docs/backups.md"):
        text = (ROOT / relative).read_text()
        assert "verify_image.sh" in text, relative
        if relative != "docs/backups.md":
            assert "sigstore.dev/cosign" in text, relative
    install = (ROOT / "docs" / "install-compose.md").read_text()
    left_out = install.split("## What this route leaves out", 1)[1].split("\n## ", 1)[0]
    assert "signature is not checked" in left_out
    upgrading = (ROOT / "docs" / "upgrading.md").read_text()
    app_only = upgrading.split("4. **If the database image is unchanged", 1)[1]
    app_only = app_only.split("```sh", 1)[1].split("```", 1)[0]
    assert app_only.index("scripts/verify_image.sh") < app_only.index("docker compose up -d")
    assert "docker compose pull\n" not in install
    assert "compose pull app" not in install


def test_track_v1_guides_name_the_signature_check():
    # Following v1 has a signature check when cosign is installed; no guide
    # may still say it has none.
    upgrading = (ROOT / "docs" / "upgrading.md").read_text()
    track = upgrading.split("\n## Track `v1`\n", 1)[1].split("\n## ", 1)[0]
    assert "scripts/verify_image.sh --track v1" in track
    assert "sigstore.dev/cosign" in track
    assert "install-compose.md#upgrading" in track
    assert track.index("docker pull ghcr.io/meandrousshark/odograph:v1") < track.index(
        "scripts/verify_image.sh --track v1"
    )
    install = (ROOT / "docs" / "install-compose.md").read_text()
    upgrade = install.split("\n## Upgrading\n", 1)[1]
    assert "./verify_image.sh --track v1" in upgrade
    assert "releases/download/vX.Y.Z/verify_image.sh" in upgrade
    left_out = install.split("## What this route leaves out", 1)[1].split("\n## ", 1)[0]
    assert "only in the full checkout" not in left_out
    assert "attached to\n  the release ([Upgrading](#upgrading))" in left_out
    for relative in ("README.md", "docs/install-compose.md", "docs/upgrading.md",
                     "docs/security.md", "docs/releasing.md"):
        text = (ROOT / relative).read_text()
        assert "does not check the image signature" not in text, relative
        assert "exact release tags only" not in text, relative
    assert "--track v1" in (ROOT / "docs" / "security.md").read_text()


def test_quickstart_says_an_override_is_checked_not_ignored():
    readme = (ROOT / "README.md").read_text()
    critical = readme.split("## Quick start", 1)[1].split("## Connect your phone", 1)[0]
    assert "not one replaced by an" not in critical
    assert "stops if the override replaces that image or builds" in critical


_RELEASE_ASSET = "https://github.com/MeandrousShark/odograph/releases/download/vX.Y.Z/compose.yaml"
_RAW_PREFIX = "https://raw.githubusercontent.com/MeandrousShark/odograph/vX.Y.Z/"


def _first_sh_block(text: str, heading: str) -> str:
    # Mirrors how the release smoke finds the install block: the first sh
    # fence after the exact heading.
    section = text.split(f"\n{heading}\n", 1)[1]
    return section.split("\n```sh\n", 1)[1].split("\n```", 1)[0]


def test_minimal_install_block_is_guarded_and_uses_the_release_asset():
    install = (ROOT / "docs" / "install-compose.md").read_text()
    block = _first_sh_block(install, "## Install")
    lines = [line.strip() for line in block.splitlines()]

    assert f"curl -fsSLO {_RELEASE_ASSET}" in lines
    assert f"curl -fsSLO {_RAW_PREFIX}.env.example" in lines
    # The asset pins the image by digest; the raw repository file does not.
    assert f"{_RAW_PREFIX}compose.yaml" not in install
    # The secrets are generated into variables under set -e and before set -C,
    # so a failed openssl stops the block before .env exists. They reach .env
    # only through the printf builtin, never an argument of another command.
    order = [
        "set -eu",
        "umask 077",
        "mkdir odograph",
        "cd odograph",
        f"curl -fsSLO {_RELEASE_ASSET}",
        "pg_password=$(openssl rand -hex 32)",
        "session_secret=$(openssl rand -hex 32)",
        "set -C",
        "printf 'POSTGRES_PASSWORD=%s\\n' \"$pg_password\"",
        "printf 'SESSION_SECRET=%s\\n' \"$session_secret\"",
        "} > .env",
        # Not `) && ...`: a subshell on the left of && runs with set -e off.
        ")",
        "install_status=$?",
        '[ "$install_status" -eq 0 ] && cd odograph && docker compose up -d',
    ]
    positions = [lines.index(step) for step in order]
    assert positions == sorted(positions)
    assert block.count("openssl") == 2
    assert "COMPOSE_PROJECT_NAME=odograph" in block

    after = install.split(block, 1)[1].split("\n## ", 1)[0]
    wait = after.index("http://127.0.0.1:8077/healthz")
    assert wait < after.index("docker compose exec app python -m app.manage_account create-admin")


def test_minimal_upgrade_verifies_a_backup_before_taking_the_new_asset():
    install = (ROOT / "docs" / "install-compose.md").read_text()
    section = install.split("\n## Upgrading\n", 1)[1]
    assert section.index("upgrading.md#database-image-changes") < section.index("```sh")
    block = _first_sh_block(install, "## Upgrading")
    steps = [
        "./backup_database.sh --output",
        "./restore_database.sh --verify-only",
        "cp .env ",
        "cp compose.yaml compose.yaml.previous",
        _RELEASE_ASSET,
        "docker compose up -d",
        "http://127.0.0.1:8077/healthz",
    ]
    positions = [block.index(step) for step in steps]
    assert positions == sorted(positions)
    assert "upgrading.md#rollback" in section
    # The wait is bounded like the install wait: 36 tries of 5 s, then exit 1.
    assert "until curl -fsS http://127.0.0.1:8077/healthz; do sleep" not in block
    assert "-lt 36 ] ||" in block and "sleep 5" in block
    assert "not healthy after 3 minutes" in block and "exit 1" in block


def test_compose_preserves_state_and_waits_for_healthy_database():
    compose = yaml.safe_load((ROOT / "compose.yaml").read_text())
    db = compose["services"]["db"]
    app = compose["services"]["app"]

    assert db["volumes"] == ["dbdata:/var/lib/postgresql/data"]
    assert "dbdata" in compose["volumes"]
    assert db["restart"] == "unless-stopped"
    assert app["restart"] == "unless-stopped"
    assert app["depends_on"] == {"db": {"condition": "service_healthy"}}
    assert app["ports"] == ["127.0.0.1:8077:8000"]


def test_operator_guides_cover_both_supported_reverse_proxy_examples():
    guide = (ROOT / "docs" / "reverse-proxy.md").read_text()

    assert "## Caddy" in guide
    assert "reverse_proxy 127.0.0.1:8077" in guide
    assert "## nginx" in guide
    assert "proxy_pass http://127.0.0.1:8077" in guide
    assert "proxy_set_header X-Forwarded-Proto $scheme" in guide
