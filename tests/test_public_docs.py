"""Checks for the public contributor documentation, links and assets."""

from __future__ import annotations

import re
import subprocess
import textwrap
import unicodedata
from pathlib import Path
from urllib.parse import unquote, urlsplit

import pytest


ROOT = Path(__file__).resolve().parents[1]

PUBLIC_MARKDOWN = (
    "AGENTS.md",
    "CLAUDE.md",
    "README.md",
    "SECURITY.md",
    "CONTRIBUTING.md",
    "ai-contribution.md",
    "THIRD_PARTY_NOTICES.md",
    "CHANGELOG.md",
    "docs/accounts.md",
    "docs/backups.md",
    "docs/configuration.md",
    "docs/detection.md",
    "docs/install-compose.md",
    "docs/known-issues.md",
    "docs/oidc.md",
    "docs/osrm.md",
    "docs/owntracks.md",
    "docs/privacy.md",
    "docs/releasing.md",
    "docs/reverse-proxy.md",
    "docs/security.md",
    "docs/traccar.md",
    "docs/upgrading.md",
    "docs/usage.md",
)
PUBLIC_IMAGES = (
    "docs/images/usage-dashboard.png",
    "docs/images/usage-review.png",
    "docs/images/usage-trips.png",
    "docs/images/usage-report.png",
)
PUBLIC_TOP_LEVEL_FILES = (
    "LICENSE",
    ".dockerignore",
    ".env.example",
    ".gitignore",
    "compose.build.override.yml",
    "compose.try.yaml",
    "compose.yaml",
    "Dockerfile",
    "pyproject.toml",
    "requirements-dev.lock",
    "requirements-dev.txt",
    "requirements.lock",
    "requirements.txt",
)
PUBLIC_FILES = frozenset((*PUBLIC_MARKDOWN, *PUBLIC_IMAGES, *PUBLIC_TOP_LEVEL_FILES))
PUBLIC_DIRECTORIES = (".github", "app", "docker", "migrations", "scripts", "static", "tests")

_LINK_START = re.compile(r"(?P<image>!?)(?:\[[^\]\n]*\])\(")
_ATX_HEADING = re.compile(r"^ {0,3}(?P<marks>#{1,6})(?:[ \t]+|$)(?P<text>.*?)\s*#*\s*$")


def _mask_code(text: str) -> str:
    """Replace fenced and inline code with spaces, preserving offsets."""
    chars = list(text)
    in_fence = False
    fence_marker = ""
    offset = 0
    for line in text.splitlines(keepends=True):
        line_without_newline = line.rstrip("\r\n")
        stripped = line_without_newline.lstrip()
        if in_fence:
            if stripped.startswith(fence_marker):
                in_fence = False
            for index in range(offset, offset + len(line_without_newline)):
                chars[index] = " "
        else:
            marker = next((value for value in ("```", "~~~") if stripped.startswith(value)), None)
            if marker:
                in_fence = True
                fence_marker = marker
                for index in range(offset, offset + len(line_without_newline)):
                    chars[index] = " "
        offset += len(line)

    masked = "".join(chars)
    chars = list(masked)
    index = 0
    while index < len(masked):
        if masked[index] != "`":
            index += 1
            continue
        end = index
        while end < len(masked) and masked[end] == "`":
            end += 1
        run = masked[index:end]
        close = masked.find(run, end)
        if close == -1:
            index = end
            continue
        for position in range(index, close + len(run)):
            if chars[position] != "\n":
                chars[position] = " "
        index = close + len(run)
    return "".join(chars)


def _link_destination_end(text: str, opening_parenthesis: int) -> int:
    depth = 0
    escaped = False
    for index in range(opening_parenthesis, len(text)):
        char = text[index]
        if escaped:
            escaped = False
        elif char == "\\":
            escaped = True
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                return index
    return -1


def _iter_links(text: str):
    masked = _mask_code(text)
    for match in _LINK_START.finditer(masked):
        end = _link_destination_end(text, match.end() - 1)
        if end == -1:
            continue
        yield match.group("image") == "!", text[match.end() : end]


def _destination(raw: str) -> str:
    value = raw.strip()
    if value.startswith("<"):
        close = value.find(">", 1)
        return value[1:close] if close != -1 else value
    return value.split(None, 1)[0] if value else ""


def _github_heading_slug(text: str) -> str:
    text = re.sub(r"<[^>]*>", "", text)
    text = re.sub(r"!\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = text.replace("`", "")
    text = unicodedata.normalize("NFKC", text).lower()
    text = "".join(char for char in text if char.isalnum() or char in " _-")
    text = re.sub(r"\s+", "-", text)
    return text.strip("-")


def _heading_ids(text: str) -> set[str]:
    ids: set[str] = set()
    duplicate_counts: dict[str, int] = {}
    masked = _mask_code(text)
    for line, masked_line in zip(text.splitlines(), masked.splitlines()):
        if not _ATX_HEADING.match(masked_line):
            continue
        match = _ATX_HEADING.match(line)
        assert match is not None
        heading_text = line[match.start("text") : match.end("text")]
        slug = _github_heading_slug(heading_text)
        if not slug:
            continue
        count = duplicate_counts.get(slug, 0)
        duplicate_counts[slug] = count + 1
        ids.add(slug if count == 0 else f"{slug}-{count}")
    return ids


def _link_errors(root: Path, markdown_paths: tuple[str, ...] = PUBLIC_MARKDOWN) -> list[str]:
    errors: list[str] = []
    allowed_files = PUBLIC_FILES
    for relative in markdown_paths:
        source = root / relative
        if not source.is_file():
            errors.append(f"{relative}: public Markdown file is missing")
            continue
        text = source.read_text(encoding="utf-8")
        for is_image, raw in _iter_links(text):
            target = _destination(raw)
            parsed = urlsplit(target)
            if parsed.scheme or parsed.netloc:
                continue
            path_part = unquote(parsed.path)
            if path_part.startswith("/"):
                candidate = root / path_part.lstrip("/")
            elif path_part:
                candidate = source.parent / path_part
            else:
                candidate = source
            try:
                target_relative = candidate.resolve().relative_to(root.resolve()).as_posix()
            except ValueError:
                target_relative = ""
            target_is_public = target_relative in allowed_files or any(
                target_relative == directory or target_relative.startswith(f"{directory}/")
                for directory in PUBLIC_DIRECTORIES
            )
            if not target_relative or not target_is_public:
                kind = "image" if is_image else "link"
                errors.append(f"{relative}: local {kind} target is not public: {target}")
                continue
            if not candidate.exists():
                errors.append(f"{relative}: local target does not exist: {target}")
                continue
            if parsed.fragment:
                if target_relative not in PUBLIC_MARKDOWN:
                    errors.append(f"{relative}: fragment target is not Markdown: {target}")
                    continue
                fragment = unquote(parsed.fragment).lower()
                if fragment not in _heading_ids(candidate.read_text(encoding="utf-8")):
                    errors.append(f"{relative}: heading anchor does not exist: {target}")
    return errors


def test_public_document_inventory_and_images_exist():
    for relative in (*PUBLIC_MARKDOWN, *PUBLIC_IMAGES):
        path = ROOT / relative
        assert path.is_file(), f"approved public path is missing: {relative}"
        if relative in PUBLIC_IMAGES:
            assert path.stat().st_size > 0, f"public image is empty: {relative}"


def test_public_markdown_local_links_and_fragments_resolve():
    assert _link_errors(ROOT) == []


def test_heading_anchor_supports_inline_code_and_duplicate_github_slugs(tmp_path):
    document = tmp_path / "guide.md"
    document.write_text("## Run `compose up`\n\n## Run compose up\n")

    assert _heading_ids(document.read_text()) == {"run-compose-up", "run-compose-up-1"}


def test_invalid_link_fixture_is_rejected_without_scanning_private_docs(tmp_path):
    """Keep the deliberately broken fixture outside the real inventory."""
    (tmp_path / "README.md").write_text("[broken](missing.md#nowhere)\n")

    assert _link_errors(tmp_path, ("README.md",)) == [
        "README.md: local link target is not public: missing.md#nowhere"
    ]


@pytest.mark.parametrize(
    "private_name",
    ["DES" + "IGN.md", "HAND" + "OFF.md", "MAINTAINER-" + "RUNBOOK.md"],
)
def test_private_documents_are_not_part_of_public_markdown_inventory(private_name):
    assert all(Path(relative).name != private_name for relative in PUBLIC_MARKDOWN)


_IDENTITY_REGEXP_FLAG = re.compile(
    r"--certificate-identity-regexp(?:=|[ \t]+|[ \t]*\\\n[ \t]*)"
    r"(?P<value>'[^'\n]*'|\"[^\"\n]*\"|[^\s'\"]+)"
)
# Wildcards that would let the owner, repository or workflow file vary.
_IDENTITY_WILDCARDS = (".*", ".+", "[^", "\\S", "\\w", "(?")


def _identity_regexp_errors(root: Path, relative_paths) -> list[str]:
    errors = []
    for relative in relative_paths:
        text = (root / relative).read_text(encoding="utf-8")
        for match in _IDENTITY_REGEXP_FLAG.finditer(text):
            raw = match.group("value")
            value = raw[1:-1] if raw[:1] in "'\"" else raw
            if not (value.startswith("^") and value.endswith("$")):
                errors.append(f"{relative}: certificate identity regexp is not anchored: {raw}")
                continue
            # Only the part before the tag separator names owner, repo and workflow.
            identity = value[1:-1].split("@", 1)[0]
            bad = [token for token in _IDENTITY_WILDCARDS if token in identity]
            if bad:
                errors.append(
                    f"{relative}: certificate identity regexp has a wildcard "
                    f"in the owner, repository or workflow file: {raw}"
                )
    return errors


def _identity_regexp_scan_paths() -> list[str]:
    paths = list(PUBLIC_MARKDOWN)
    for pattern in ("scripts/*", ".github/workflows/*.yml"):
        paths.extend(
            str(path.relative_to(ROOT)) for path in sorted(ROOT.glob(pattern)) if path.is_file()
        )
    return paths


def test_certificate_identity_regexps_are_anchored_and_name_one_workflow():
    assert _identity_regexp_errors(ROOT, _identity_regexp_scan_paths()) == []


def test_certificate_identity_regexp_scanner_rejects_loose_patterns(tmp_path):
    loose = {
        "unanchored.md": "cosign verify --certificate-identity-regexp "
        "'https://github\\.com/o/r/\\.github/workflows/release\\.yml@refs/tags/v1'\n",
        "any-owner.md": "cosign verify --certificate-identity-regexp "
        "'^https://github\\.com/.*/\\.github/workflows/release\\.yml@refs/tags/.*$'\n",
        "any-workflow.md": 'cosign verify --certificate-identity-regexp "^https://github.com/$REPOSITORY'
        '/.github/workflows/.*@refs/tags/$VERSION$"\n',
        "continued.sh": "cosign verify \\\n  --certificate-identity-regexp "
        "'^https://github\\.com/[^/]+/repo/\\.github/workflows/release\\.yml@refs/tags/v1$'\n",
    }
    for name, content in loose.items():
        (tmp_path / name).write_text(content)
    (tmp_path / "exact.md").write_text(
        "cosign verify \\\n  --certificate-identity-regexp "
        "'^https://github\\.com/Owner/repo/\\.github/workflows/release\\.yml@refs/tags/v[0-9]+\\.[0-9]+\\.[0-9]+$'\n"
    )

    errors = _identity_regexp_errors(tmp_path, [*loose, "exact.md"])

    assert [error.split(":", 1)[0] for error in errors] == list(loose)


def _section(relative: str, heading: str) -> str:
    text = (ROOT / relative).read_text(encoding="utf-8")
    level = heading.split(" ", 1)[0]
    body = text.split(f"\n{heading}\n", 1)[1]
    return re.split(rf"^#{{1,{len(level)}}} ", body, maxsplit=1, flags=re.MULTILINE)[0]


@pytest.mark.parametrize("heading", [
    "### Database image security rebuilds", "### Upgrading the PostGIS database image",
])
def test_database_image_changes_record_the_running_image_before_the_app_stops(heading):
    before_stop = _section("docs/upgrading.md", heading).split("docker compose stop app", 1)[0]
    assert "Record the running app image as [above](#before-any-upgrade)" in " ".join(before_stop.split())


def _sh_blocks(text: str) -> list[str]:
    return [textwrap.dedent(block) for block in re.findall(r"^ *```sh\n(.*?)^ *```$", text, re.MULTILINE | re.DOTALL)]


def _unchained_starts(block: str) -> list[str]:
    """Starts of the app that a failed image check before them would not stop."""
    if re.search(r"^\($\n\s+set -e", block, re.MULTILINE):
        return []
    checked = False
    offenders = []
    for command in re.split(r"(?<!&&)(?<!\\)\n", block):
        if command.lstrip().startswith("#"):
            continue
        # Within one `&&` chain a failed check stops the rest.
        if checked and re.search(r"compose up -d(?! db\b)", command):
            offenders.append(command.strip())
        checked = checked or bool(re.search(r"verify_image\.sh(\s|$)|docker pull \S*odograph:v1\b", command))
    return offenders


def test_guides_start_the_app_only_if_the_image_check_passed():
    checking = 0
    for relative in PUBLIC_MARKDOWN:
        for block in _sh_blocks((ROOT / relative).read_text(encoding="utf-8")):
            assert _unchained_starts(block) == [], relative
            checking += "verify_image.sh" in block and "up -d" in block
    assert checking >= 4


def test_guides_that_verify_the_image_tell_podman_users_to_check_it_in_podman():
    """Otherwise a host with both engines checks Docker's image and runs Podman's."""
    checked = []
    for relative in PUBLIC_MARKDOWN:
        text = (ROOT / relative).read_text(encoding="utf-8")
        blocks = [block for block in _sh_blocks(text) if re.search(r"verify_image\.sh(\s|$)", block)]
        if blocks:
            checked.append(relative)
            assert "`export CONTAINER_RUNTIME=podman COMPOSE_CMD=podman-compose`" in text or all(
                "CONTAINER_RUNTIME=podman" in block for block in blocks), relative
    assert {"README.md", "docs/backups.md", "docs/upgrading.md"} <= set(checked)


@pytest.mark.parametrize(("block", "chained"), [
    ("scripts/verify_image.sh &&\n  docker compose up -d\n", True),
    ("(\n    set -e\n    scripts/verify_image.sh\n    docker compose up -d\n)\n", True),
    ("scripts/verify_image.sh\ndocker compose up -d db\n", True),
    ("scripts/verify_image.sh\ndocker compose up -d\n", False),
    ("scripts/verify_image.sh && echo ok\ndocker compose up -d\n", False),
    ("scripts/verify_image.sh --track v1\npodman-compose up -d app\n", False),
])
def test_the_chaining_check_tells_a_stopped_start_from_a_free_one(block, chained):
    assert (_unchained_starts(block) == []) is chained


_FAKE_ENGINE = r"""#!/bin/sh
case "$*" in
    "compose ps -q app") printf '%s' "$FAKE_APP" ;;
    "inspect --format "*) [ -n "$4" ] && [ -z "$FAKE_INSPECT_FAILS" ] || exit 1; echo sha256:image ;;
    "image inspect --format "*) [ -n "$5" ] || exit 1; printf '%s\n' "$FAKE_RECORD" ;;
    *) exit 90 ;;
esac
"""
_RECORD = "v1.9.0 sha256:" + "a" * 64 + " sha256:" + "b" * 64 + ' {"Cmd":["serve"]}'


def _record_and_compare_blocks() -> tuple[str, str]:
    record = [block for block in _sh_blocks(_section("docs/upgrading.md", "## Before any upgrade"))
              if "> backups/pre-upgrade.image" in block]
    compare = [block for block in _sh_blocks(_section("docs/upgrading.md", "## Rollback")) if "same image" in block]
    assert len(record) == len(compare) == 1
    return record[0], compare[0]


def _run_block(tmp_path, block: str, *, app="c1", record=_RECORD, inspect_fails=""):
    (tmp_path / "bin").mkdir(exist_ok=True)
    engine = tmp_path / "bin" / "docker"
    engine.write_text(_FAKE_ENGINE)
    engine.chmod(0o755)
    return subprocess.run(["sh"], input=block, cwd=tmp_path, capture_output=True, text=True, timeout=30, env={
        "PATH": f"{tmp_path / 'bin'}:/usr/bin:/bin", "FAKE_APP": app, "FAKE_RECORD": record,
        "FAKE_INSPECT_FAILS": inspect_fails})


BROKEN_INSPECTS = [{"app": ""}, {"app": "c1\nc2"}, {"inspect_fails": "1"}, {"record": ""}, {"record": "v1.9.0"},
                   {"record": _RECORD.removeprefix("v1.9.0")}, {"record": _RECORD.split(" {")[0]}]


@pytest.mark.parametrize("broken", BROKEN_INSPECTS)
def test_recording_the_running_image_saves_a_whole_record_or_none(tmp_path, broken):
    record, _ = _record_and_compare_blocks()

    result = _run_block(tmp_path, record)
    assert (result.returncode, result.stdout) == (0, "v1.9.0\n")
    assert (tmp_path / "backups/pre-upgrade.image").read_text() == _RECORD + "\n"

    # An older record must not pass for a new one either.
    assert _run_block(tmp_path, record, **broken).returncode != 0
    assert not (tmp_path / "backups/pre-upgrade.image").exists()


def test_the_podman_lookup_finds_one_running_container_or_says_so(tmp_path):
    record, _ = _record_and_compare_blocks()
    lookup, = [block for block in _sh_blocks(_section("docs/upgrading.md", "## Before any upgrade"))
               if block.startswith('ids="$(podman-compose ps -q)"')]
    block = record.replace('app="$(docker compose ps -q app)"\n', lookup)
    assert block != record
    (tmp_path / "bin").mkdir()
    for name, body in {
        "podman-compose": 'echo 1a; echo 2b; echo 3c; exit "${FAKE_PS_EXIT:-0}"',
        # The template prints an empty line for every other container.
        "podman": 'printf "\\n%b\\n" "$FAKE_APP"; [ "$*" = "inspect --format $3 1a 2b 3c" ] && exit "${FAKE_FOUND_EXIT:-0}"',
    }.items():
        (tmp_path / "bin" / name).write_text(f"#!/bin/sh\n{body}\n")
        (tmp_path / "bin" / name).chmod(0o755)

    assert _run_block(tmp_path, block, app="2b").stdout == "v1.9.0\n"
    for wrong in ("", "1a\\n2b"):
        result = _run_block(tmp_path, block, app=wrong)
        assert result.returncode == 1
        assert result.stderr == "error: need exactly one running app container\n"
    # An ID printed by a command that failed is not taken.
    for failing in ("FAKE_PS_EXIT", "FAKE_FOUND_EXIT"):
        result = _run_block(tmp_path, f"export {failing}=1\n{block}", app="2b")
        assert result.returncode == 1 and result.stdout == ""


def test_comparing_the_rolled_back_image_needs_two_equal_records(tmp_path):
    _, compare = _record_and_compare_blocks()
    (tmp_path / "backups/rollback").mkdir(parents=True)
    saved = tmp_path / "backups/pre-upgrade.image"

    saved.write_text(_RECORD + "\n")
    assert _run_block(tmp_path, compare).stdout == "same image\n"
    for wrong in (*BROKEN_INSPECTS, {"record": _RECORD.replace("v1.9.0", "v1.9.1")},
                  {"record": _RECORD.replace("serve", "other")}):
        result = _run_block(tmp_path, compare, **wrong)
        assert result.returncode != 0 and "same image" not in result.stdout
    # Two failures are not equal records.
    saved.write_text("\n")
    result = _run_block(tmp_path, compare, record="")
    assert result.returncode != 0 and "same image" not in result.stdout


def test_every_upgrade_block_stops_at_the_first_failed_command():
    for block in _sh_blocks((ROOT / "docs/upgrading.md").read_text(encoding="utf-8")):
        if block.startswith("(\n    set -e"):
            assert block.endswith("\n)\n")
            continue
        if block.startswith("ids="):
            continue  # Lines for the group in the block above it.
        assert ";" not in re.sub(r"\buntil [^\n]*; do [^\n]*; done", "", block), block
        commands = [line for line in re.split(r"(?<!&&)(?<!\\)\n", block.strip()) if not line.startswith("#")]
        assert len(commands) == 1, block


def test_no_guide_block_hides_a_failed_command_in_a_comparison():
    """`set -e` sees neither a failure inside `test "$(...)"` nor one before a pipe."""
    for relative in ("docs/upgrading.md", "docs/backups.md", "docs/install-compose.md"):
        for block in _sh_blocks((ROOT / relative).read_text(encoding="utf-8")):
            assert not re.search(r'\btest [^\n]*"\$\(', block), relative
            assert not re.search(r"\| *(diff|tee)\b", block), relative


def test_going_back_never_starts_the_old_volume_while_the_override_follows_v1():
    """The `v1` tag has moved by then, so the old project would be migrated."""
    section = _section("docs/upgrading.md", "### Upgrading the PostGIS database image")
    going_back = " ".join(section.split("\nTo go back, ", 1)[1].split())
    assert "An install that follows `v1` must not start the old project" in going_back
    assert "[Rollback](#rollback)" in going_back

    steps = _section("docs/upgrading.md", "## Rollback")
    unpinned = steps.index("remove its `image` and")
    verified = steps.index("backups/rollback/verify_image.sh &&")
    assert unpinned < verified < steps.index("docker compose up -d")


def test_disaster_recovery_downloads_the_scripts_that_rollback_runs():
    first_step = _section("docs/upgrading.md", "## Rollback").split("\n2. ", 1)[0]
    for script in ("verify_image.sh", "restore_database.sh"):
        assert f"-o backups/rollback/{script} " in first_step
    recovery = " ".join(_section("docs/backups.md", "## Disaster recovery").split())
    assert "do step 1 of [Rollback](upgrading.md#rollback)" in recovery
    assert "then continue from its step 3" in recovery


def test_nginx_example_replaces_x_forwarded_for_with_the_connecting_address():
    """Appending keeps a client-supplied value ahead of the proxy's own."""
    appending = "$proxy_add_x_forwarded_for"
    documents = [ROOT / "README.md", *sorted((ROOT / "docs").rglob("*.md"))]
    offenders = [
        path.relative_to(ROOT).as_posix()
        for path in documents
        if appending in path.read_text(encoding="utf-8")
    ]
    assert offenders == []

    proxy_guide = (ROOT / "docs/reverse-proxy.md").read_text(encoding="utf-8")
    nginx_block = proxy_guide.split("```nginx", 1)[1].split("```", 1)[0]
    assert "proxy_set_header X-Forwarded-For $remote_addr;" in nginx_block


def test_third_party_notices_cover_bundled_native_libraries_and_the_database_image():
    notices = (ROOT / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8")
    native = notices.split("## Native libraries bundled in Python wheels", 1)[1].split("\n## ", 1)[0]
    locked = {
        line.split("==", 1)[0].lower()
        for line in (ROOT / "requirements.lock").read_text().splitlines()
        if "==" in line and not line.startswith((" ", "#"))
    }
    wheels = re.findall(r"^\| ([A-Za-z0-9_.-]+) \|", native, re.M)
    named = [wheel.lower() for wheel in wheels if wheel not in ("Wheel", "---")]
    assert named
    assert set(named) <= locked
    for wheel in ("psycopg-binary", "cryptography", "lxml"):
        assert wheel in named

    database = notices.split("## Published database image", 1)[1].split("\n## ", 1)[0]
    compose = (ROOT / "compose.yaml").read_text()
    image = re.search(r"image: (ghcr\.io/meandrousshark/odograph-postgis)@", compose).group(1)
    assert f"`{image}`" in database
    assert "docker/postgis/Dockerfile" in database
    for component in ("PostgreSQL", "PostGIS"):
        assert f"| {component} |" in database
