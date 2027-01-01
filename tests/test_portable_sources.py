"""Which portable bundles the importer accepts, by version alone.

Every migration from the schema floor on needs a decision: a bundle exported
at that schema is an accepted source, or it is refused with a reason.
"""
from __future__ import annotations

import pytest

from app.db import SCHEMA_FLOOR, known_migrations
from app.portable import FORMAT, importer
from app.portable.importer import (
    ACCEPTED_SOURCES, REFUSED_SCHEMAS, PortableImportError, check_bundle_source,
)

CONVERT = "Import it into an empty account on the latest 1.x release, export it again there"


def _undecided(known) -> list[int]:
    accepted = {schema for _, schema in ACCEPTED_SOURCES}
    return sorted(version for version in known if version >= SCHEMA_FLOOR
                  and (version in accepted) == bool(REFUSED_SCHEMAS.get(version, "").strip()))


def test_every_known_migration_is_an_accepted_source_or_refused_with_a_reason():
    known = known_migrations()
    assert _undecided(known) == [], (
        "add each migration to ACCEPTED_SOURCES or REFUSED_SCHEMAS in app/portable/importer.py")
    assert _undecided(known | {9999}) == [9999]
    decided = {schema for _, schema in ACCEPTED_SOURCES} | set(REFUSED_SCHEMAS)
    assert decided <= known and min(decided) >= SCHEMA_FLOOR
    assert (3, SCHEMA_FLOOR) in ACCEPTED_SOURCES


def _refusal(payload):
    try:
        check_bundle_source(payload)
    except PortableImportError as refusal:
        return refusal
    return None


@pytest.mark.parametrize("format_version,schema_version,message", [
    (3, 52, None),
    (1, 21, f"(format version 1), which this release does not import. {CONVERT}"),
    (2, 25, f"(format version 2), which this release does not import. {CONVERT}"),
    (2, 52, f"(format version 2), which this release does not import. {CONVERT}"),
    (3, 51, f"(schema version 51), which this release does not import. {CONVERT}"),
    (3, 53, "(schema version 53). Update this instance to a newer release"),
    (3, 101, "(schema version 101). Update this instance to a newer release"),
    (4, 52, "(format version 4). Update this instance to a newer release"),
    (999, 21, "(format version 999). Update this instance to a newer release"),
])
def test_a_source_is_accepted_or_told_what_to_do(format_version, schema_version, message):
    refusal = _refusal({"format": FORMAT, "format_version": format_version, "schema_version": schema_version})

    if message is None:
        assert refusal is None
    else:
        assert (refusal.error, refusal.status_code) == ("schema_version_mismatch", 409)
        assert message in refusal.detail


def test_a_schema_refused_for_a_reason_says_it(monkeypatch):
    monkeypatch.setitem(REFUSED_SCHEMAS, 60, "it holds no trips.")
    refusal = _refusal({"format": FORMAT, "format_version": 3, "schema_version": 60})
    assert refusal.detail == "This release does not import bundles with schema version 60: it holds no trips."


@pytest.mark.parametrize("format_version,schema_version,message", [
    (3, 52, None),
    (4, 100, None),
    (4, 52, "format version 4 and schema version 52. Update the instance that exported it"),
    (3, 100, "format version 3 and schema version 100. Update the instance that exported it"),
    (2, 100, f"(format version 2), which this release does not import. {CONVERT}"),
    (5, 100, "(format version 5). Update this instance to a newer release"),
    (4, 101, "(schema version 101). Update this instance to a newer release"),
])
def test_two_accepted_formats_call_nothing_unknown_that_is_known(
    monkeypatch, format_version, schema_version, message,
):
    known = known_migrations() | {100}
    monkeypatch.setattr(importer, "ACCEPTED_SOURCES", frozenset({(3, 52), (4, 100)}))
    monkeypatch.setattr(importer, "known_migrations", lambda: known)
    monkeypatch.setattr(importer, "SUPPORTED_FORMAT_VERSIONS", (1, 2, 3, 4))
    refusal = _refusal({"format": FORMAT, "format_version": format_version, "schema_version": schema_version})

    assert refusal is None if message is None else message in refusal.detail


def test_a_bundle_without_readable_versions_is_left_to_the_full_check():
    for payload in (None, [], {}, {"format": "other", "format_version": 1, "schema_version": 21},
                    {"format": FORMAT, "format_version": True, "schema_version": 21},
                    {"format": FORMAT, "format_version": 0, "schema_version": 52},
                    {"format": FORMAT, "format_version": 4.0, "schema_version": 52},
                    {"format": FORMAT, "format_version": 4},
                    {"format": FORMAT, "schema_version": 52},
                    {"format": FORMAT, "format_version": 3, "schema_version": "51"}):
        assert _refusal(payload) is None
