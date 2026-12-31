"""scripts/trip_record.py's files, output and comparison, without a database."""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "trip_record.py"

_TRIP = {"account_id": 1, "account": "someone@example.invalid", "device": "phone", "trip_id": 987654321,
         "category": "business", "notes": "private note", "distance_m": 1000.5, "expenses": []}
_RESHAPE = {"account_id": 1, "device": "phone", "kind": "discard", "range_start": "2026-01-01T00:00:00+00:00"}
_SUMMARY = [["Annual Mileage Report"], ["Tax Year", 2026], [], ["Status", "Complete"], ["Business miles", 10.0], [],
            ["Business mileage by month"], ["Month", "Miles"], ["January", 10.0], [],
            ["Year-end readiness"], ["one sentence"], []]
_YEAR = {"account_id": 1, "account": "someone@example.invalid", "timezone": "UTC", "year": 2026, "summary": _SUMMARY}


def _run(*args):
    # A capture must be private whatever the caller's umask is.
    return subprocess.run([sys.executable, str(SCRIPT), *map(str, args)], capture_output=True, text=True,
                          timeout=20, preexec_fn=lambda: os.umask(0o022))


def _source(tmp_path, *lines, ledger=(51, 52), status=0):
    """A command that answers the ledger query, then the given lines."""
    command = tmp_path / "source.py"
    command.write_text(
        "import sys\nsql = sys.stdin.read()\nprint('compose frontend noise')\n"
        f"rows = {[f'migration {v}' for v in ledger] + [f'end {len(ledger)}']!r} if 'schema_migrations' in sql else {list(lines)!r}\n"
        f"print('\\n'.join(rows))\nsys.exit({status})\n")
    return [sys.executable, command]


def _capture(tmp_path, name, trips=(_TRIP,), reshapes=(_RESHAPE,), years=()):
    lines = [f"trip {json.dumps(trip)}" for trip in trips] + [f"reshape {json.dumps(row)}" for row in reshapes]
    results = [_run("trips", "--dir", tmp_path / "records", "--name", name, "--",
                    *_source(tmp_path, *lines, f"end {len(lines)}"))]
    if years:
        lines = [f"year {json.dumps(year)}" for year in years]
        results.append(_run("figures", "--dir", tmp_path / "records", "--name", name, "--",
                            *_source(tmp_path, *lines, f"end {len(lines)}")))
    for result in results:
        assert result.returncode == 0, result.stderr
    return results


def _assert_private(text):
    for value in (str(_TRIP["trip_id"]), _TRIP["account"], _TRIP["notes"]):
        assert value not in text


def test_captures_are_private_and_never_overwritten(tmp_path):
    results = _capture(tmp_path, "before", years=[_YEAR])
    records = tmp_path / "records"
    for result in results:
        _assert_private(result.stdout + result.stderr)
    assert stat.S_IMODE(records.stat().st_mode) == 0o700
    assert sorted(path.name for path in records.iterdir()) == ["before.figures", "before.trips"]
    assert {stat.S_IMODE(path.stat().st_mode) for path in records.iterdir()} == {0o600}
    first = (records / "before.trips").read_text()
    assert first.splitlines() == [
        "== trip_record ==", json.dumps(_TRIP), "== removed_or_reshaped ==", json.dumps(_RESHAPE)]

    again = _run("trips", "--dir", records, "--name", "before", "--", *_source(tmp_path, "end 0"))
    assert again.returncode == 2
    assert "already exists" in again.stderr
    assert (records / "before.trips").read_text() == first


@pytest.mark.parametrize("lines,options,code,message", [
    ([f"trip {json.dumps(_TRIP)}"], {}, 2, "output is incomplete"),
    ([f"trip {json.dumps(_TRIP)}", "end 2"], {}, 2, "output is incomplete"),
    (["end 0"], {"status": 5}, 2, "the command failed (exit 5)"),
    (["end 0"], {"ledger": (50, 51)}, 3, "older than schema 52"),
], ids=["no-end", "lost-row", "failed", "old-schema"])
def test_a_capture_that_may_miss_trips_is_refused(tmp_path, lines, options, code, message):
    result = _run("trips", "--dir", tmp_path / "records", "--name", "before", "--",
                  *_source(tmp_path, *lines, **options))
    assert result.returncode == code
    assert message in result.stderr
    assert not (tmp_path / "records" / "before.trips").exists()


def test_compare_prints_counts_and_keeps_the_details_in_the_directory(tmp_path):
    other = {**_TRIP, "trip_id": 123456789}
    changed_year = json.loads(json.dumps(_YEAR).replace('"January", 10.0', '"January", 11.0'))
    _capture(tmp_path, "before", [_TRIP, other], years=[_YEAR])
    _capture(tmp_path, "same", [_TRIP, other], years=[_YEAR])
    _capture(tmp_path, "after", [{**_TRIP, "notes": None, "category": "personal"}], [], years=[changed_year])
    records = tmp_path / "records"

    same = _run("compare", "--dir", records, "before", "same")
    assert same.returncode == 0, same.stderr

    result = _run("compare", "--dir", records, "before", "after")
    assert result.returncode == 1, result.stderr
    details = records / "before-to-after.differences"
    assert result.stdout.splitlines() == [
        "trips: 2 before, 1 after, 1 only before, 0 only after, 1 changed",
        "  category: 1",
        "  notes: 1",
        "deletions, merges and splits: 1 before, 0 after, 1 only before, 0 only after, 0 changed",
        "account years: 1 before, 1 after, 0 only before, 0 only after, 1 changed",
        "  Business mileage by month: Miles: 1",
        f"details: {details}",
    ]
    assert stat.S_IMODE(details.stat().st_mode) == 0o600
    text = details.read_text()
    assert "trips: only before: account 1 trip 123456789" in text
    assert 'trips: account 1 trip 987654321: notes: "private note" -> null' in text
    assert "account years: account 1 year 2026: Business mileage by month: Miles [January]: 10.0 -> 11.0" in text


def test_compare_refuses_captures_that_do_not_pair(tmp_path):
    _capture(tmp_path, "before", years=[_YEAR])
    _capture(tmp_path, "after")
    for names, message in ((("before", "after"), "the figures cannot be compared"), (("no", "such"), "no captures")):
        result = _run("compare", "--dir", tmp_path / "records", *names)
        assert result.returncode == 2
        assert message in result.stderr
