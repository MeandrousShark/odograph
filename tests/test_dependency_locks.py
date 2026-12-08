import re
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
HASHED_PIN = re.compile(
    r"^(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*)==(?P<version>\S+)"
    r"(?P<hashes>(?:\s+--hash=sha256:[0-9a-f]{64})+)$"
)
BASE_IMAGE = re.compile(
    r"^FROM (docker\.io/library/python:3\.13-slim@sha256:[0-9a-f]{64})$", re.MULTILINE
)


def _pinned_requirements(path: Path) -> set[str]:
    return {
        line
        for line in path.read_text().splitlines()
        if line and not line.startswith("#")
    }


def _normalized(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _hashed_pins(path: Path) -> dict[str, tuple[str, int]]:
    """Map each normalized name in a hashed lock to its version and hash count."""
    pins = {}
    joined = path.read_text().replace("\\\n", " ")
    for line in joined.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        match = HASHED_PIN.fullmatch(line.strip())
        assert match, f"unhashed or malformed lock line: {line!r}"
        name = _normalized(match["name"])
        assert name not in pins, f"{name} is locked twice"
        pins[name] = (match["version"], match["hashes"].count("--hash="))
    return pins


def _plain_pins(path: Path) -> dict[str, str]:
    pins = {}
    for line in _pinned_requirements(path):
        name, _, version = line.partition("==")
        if version:
            pins[_normalized(name)] = version
    return pins


def test_runtime_lock_hashes_every_pin():
    pins = _hashed_pins(ROOT / "requirements.lock")

    assert pins
    assert all(count >= 1 for _version, count in pins.values())
    # Platform wheels: one hash per published file, so arm64 files are covered.
    assert pins["psycopg-binary"][1] > 2
    assert pins["uvloop"][1] > 2


def test_runtime_lock_header_names_the_pinned_base_and_pip_tools():
    base = BASE_IMAGE.findall((ROOT / "Dockerfile").read_text())
    assert len(base) == 1
    recipe = "\n".join(
        line
        for line in (ROOT / "requirements.lock").read_text().splitlines()
        if line.startswith("#")
    )

    assert base[0] in recipe
    assert "pip-tools==7.7.0" in recipe
    assert "--generate-hashes" in recipe
    assert "scripts/lock_requirements.sh" in recipe
    script = (ROOT / "scripts" / "lock_requirements.sh").read_text()
    assert "PIP_TOOLS_VERSION=7.7.0" in script
    assert "--generate-hashes" in script


def test_image_installs_the_runtime_lock_with_required_hashes():
    dockerfile = (ROOT / "Dockerfile").read_text()

    assert "pip install --no-cache-dir --require-hashes -r requirements.lock" in dockerfile


def test_development_lock_contains_the_runtime_lock_and_pinned_pytest():
    runtime = {
        name: version
        for name, (version, _count) in _hashed_pins(ROOT / "requirements.lock").items()
    }
    development = _pinned_requirements(ROOT / "requirements-dev.lock")

    assert runtime.items() <= _plain_pins(ROOT / "requirements-dev.lock").items()
    assert {
        "iniconfig==2.3.0",
        "packaging==25.0",
        "pluggy==1.6.0",
        "Pygments==2.19.2",
        "pytest==9.1.1",
    } <= development


def test_openpyxl_uses_the_locked_lxml_xml_backend():
    import openpyxl

    runtime_source = _pinned_requirements(ROOT / "requirements.txt")
    runtime = _hashed_pins(ROOT / "requirements.lock")
    development = _pinned_requirements(ROOT / "requirements-dev.lock")

    assert "lxml>=6.1.3" in runtime_source
    assert runtime["lxml"][0] == "6.1.3"
    assert "lxml==6.1.3" in development
    assert openpyxl.LXML is True
