"""scripts/trip_record.py's files, output and comparison, without a database."""
from __future__ import annotations

import importlib.util
import io
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest
from openpyxl import Workbook, load_workbook

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "trip_record.py"

_EXPENSE = {"expense_id": 7, "incurred_on": "2026-01-01", "category": "parking", "amount": 7.25,
            "treatment": "fully_business", "vehicle_id": 3, "notes": None}
# The separator is a line break to str.splitlines, and not to the captures.
_TRIP = {"account_id": 1, "account": "someone@example.invalid", "device_id": 2, "device": "phone",
         "trip_id": 987654321, "started_at": "2026-01-01T00:00:00+00:00", "ended_at": "2026-01-01T01:00:00+00:00",
         "category": "business", "purpose": None, "notes": "private\u2028note", "vehicle_id": 3, "vehicle": "Car",
         "exclusion": None, "start_label": None, "end_label": None, "start_place_id": None, "end_place_id": None,
         "expenses": [_EXPENSE], "distance_m": 1000.5, "displayed_distance_m": 1000.5}
_RESHAPE = {"account_id": 1, "account": "someone@example.invalid", "device_id": 2, "device": "phone",
            "kind": "discard", "range_start": "2026-01-01T00:00:00+00:00",
            "range_end": "2026-01-01T01:00:00+00:00", "point_id": None, "point_at": None}
_SUMMARY = [["Annual Mileage Report"], ["Tax Year", 2026], [], ["Status", "Complete"], ["Business miles", 10.0], [],
            ["Business mileage by month"], ["Month", "Miles"], ["January", 10.0], [],
            ["Year-end readiness"], ["one sentence"], []]
_YEAR = {"account_id": 1, "timezone": "UTC", "year": 2026, "summary": _SUMMARY}


def _json(row):
    return json.dumps(row, ensure_ascii=False)


def _run(*args):
    # A capture must be private whatever the caller's umask is.
    return subprocess.run([sys.executable, str(SCRIPT), *map(str, args)], capture_output=True, text=True,
                          timeout=20, preexec_fn=lambda: os.umask(0o022))


def _source(tmp_path, *lines, ledger=(51, 52), status=0, first="", end="\n"):
    """A command that answers the ledger query, then the given lines. It runs
    `first`, and its errors quote a trip."""
    command = tmp_path / "source.py"
    command.write_text(
        f"import os, sys\nsql = sys.stdin.read()\nprint('compose frontend noise')\n{first}\n"
        f"print({_TRIP!r}, file=sys.stderr)\n"
        f"rows = {[f'migration {v}' for v in ledger] + [f'end {len(ledger)}']!r} if 'schema_migrations' in sql else {list(lines)!r}\n"
        f"print('\\n'.join(rows), end='\\n' if 'schema_migrations' in sql else {end!r})\nsys.exit({status})\n")
    return [sys.executable, command]


def _capture(tmp_path, name, trips=(_TRIP,), reshapes=(_RESHAPE,), years=()):
    lines = [f"trip {_json(trip)}" for trip in trips] + [f"reshape {_json(row)}" for row in reshapes]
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
    assert first.split("\n") == [
        "== trip_record ==", _json(_TRIP), "== removed_or_reshaped ==", _json(_RESHAPE), "== complete 1 1 ==", ""]
    assert (records / "before.figures").read_text().endswith("\n== complete 1 ==\n")

    again = _run("trips", "--dir", records, "--name", "before", "--", *_source(tmp_path, "end 0"))
    assert again.returncode == 2
    assert "already exists" in again.stderr
    assert (records / "before.trips").read_text() == first

    # A file that appears while the command runs is kept too.
    late = _run("trips", "--dir", records, "--name", "late", "--",
                *_source(tmp_path, "end 0", first=f"open({str(records / 'late.trips')!r}, 'w').write('other')"))
    assert late.returncode == 2
    assert "already exists" in late.stderr
    assert (records / "late.trips").read_text() == "other"
    assert not list(records.glob(".*"))


@pytest.mark.parametrize("lines,options,code,message", [
    ([f"trip {json.dumps(_TRIP)}"], {}, 2, "output is incomplete"),
    ([f"trip {json.dumps(_TRIP)}", "end 2"], {}, 2, "output is incomplete"),
    (["end 0"], {"end": ""}, 2, "output is incomplete"),
    (["end 0"], {"status": 5}, 2, "the command failed (exit 5)"),
    (["end 0"], {"ledger": (50, 51)}, 3, "older than schema 52"),
    (['trip {"trip_id": 1}', "end 1"], {}, 2, "line 2 is not a row it can hold"),
    ([f"trip {json.dumps({**_TRIP, 'expenses': [{**_EXPENSE, 'notes': 'x'}, _EXPENSE]})}", "end 1"], {}, 2,
     "line 2 is not a row it can hold"),
], ids=["no-end", "lost-row", "cut-end", "failed", "old-schema", "wrong-fields", "expense-twice"])
def test_a_capture_that_may_miss_trips_is_refused(tmp_path, lines, options, code, message):
    result = _run("trips", "--dir", tmp_path / "records", "--name", "before", "--",
                  *_source(tmp_path, *lines, **options))
    assert result.returncode == code
    assert message in result.stderr
    records = tmp_path / "records"
    assert not (records / "before.trips").exists()
    # What the command printed as errors can quote a row.
    _assert_private(result.stdout + result.stderr)
    errors = records / "before.trips.error-1"
    if errors.exists():
        assert str(errors) in result.stderr and str(_TRIP["trip_id"]) in errors.read_text()
        assert stat.S_IMODE(errors.stat().st_mode) == 0o600
    assert errors.exists() is (message.startswith(("output", "the command")))


def test_compare_prints_counts_and_keeps_the_details_in_the_directory(tmp_path):
    other = {**_TRIP, "trip_id": 123456789}
    changed_year = json.loads(json.dumps(_YEAR).replace('"January", 10.0', '"January", 11.0'))
    _capture(tmp_path, "before", [_TRIP, other], years=[_YEAR])
    _capture(tmp_path, "same", [_TRIP, other], years=[_YEAR])
    _capture(tmp_path, "after", [{**_TRIP, "notes": None, "category": "personal",
                                   "expenses": [{**_EXPENSE, "notes": "x"}]}], [], years=[changed_year])
    records = tmp_path / "records"

    same = _run("compare", "--dir", records, "before", "same")
    assert same.returncode == 0, same.stderr

    result = _run("compare", "--dir", records, "before", "after")
    assert result.returncode == 1, result.stderr
    details = records / "before-to-after.differences"
    assert result.stdout.splitlines() == [
        "trips: 2 before, 1 after, 1 only before, 0 only after, 1 changed",
        "  category: 1",
        "  expense notes: 1",
        "  notes: 1",
        "deletions, merges and splits: 1 before, 0 after, 1 only before, 0 only after, 0 changed",
        "account years: 1 before, 1 after, 0 only before, 0 only after, 1 changed",
        "  Business mileage by month: Miles: 1",
        f"details: {details}",
    ]
    assert stat.S_IMODE(details.stat().st_mode) == 0o600
    text = details.read_text()
    assert "trips: only before: account 1 trip 123456789" in text
    assert 'trips: account 1 trip 987654321: notes: "private\u2028note" -> null' in text
    assert 'trips: account 1 trip 987654321: expense notes [7]: null -> "x"' in text
    assert "account years: account 1 year 2026: Business mileage by month: Miles [January]: 10.0 -> 11.0" in text


def test_compare_keeps_summary_rows_that_share_a_name(tmp_path):
    def year(first_miles, first_car):
        return {**_YEAR, "summary": [["Title"], [], ["Miles", first_miles], ["Miles", 2], [],
                                     ["By vehicle", "Business", "Total"], ["Car", None, first_car], ["Car", None, 2]]}

    _capture(tmp_path, "before", years=[year(1, 1)])
    _capture(tmp_path, "after", years=[year(3, 3)])
    result = _run("compare", "--dir", tmp_path / "records", "before", "after")
    assert result.returncode == 1, result.stderr
    assert "  By vehicle: Total: 1\n  Miles: 1\n" in result.stdout


def test_compare_tells_a_repeated_name_from_a_numbered_one(tmp_path):
    for name, second in (("before", "Car"), ("after", "Car (2)")):
        rows = [["Title"], [], ["Miles", 1], [], ["By vehicle", "Total"], ["Car", 1], [second, 2]]
        _capture(tmp_path, name, years=[{**_YEAR, "summary": rows}])
    result = _run("compare", "--dir", tmp_path / "records", "before", "after")
    assert result.returncode == 1, result.stderr


def test_output_after_the_last_line_is_ignored(tmp_path):
    result = _run("trips", "--dir", tmp_path / "records", "--name", "before", "--",
                  *_source(tmp_path, "end 0", end="\nnotice"))
    assert result.returncode == 0, result.stderr


def test_compare_refuses_captures_that_do_not_pair(tmp_path):
    _capture(tmp_path, "before", years=[_YEAR])
    _capture(tmp_path, "after")
    for names, message in ((("before", "after"), "the figures cannot be compared"), (("no", "such"), "no captures")):
        result = _run("compare", "--dir", tmp_path / "records", *names)
        assert result.returncode == 2
        assert message in result.stderr


def test_compare_counts_a_reshape_that_was_stored_twice(tmp_path):
    _capture(tmp_path, "before", reshapes=[_RESHAPE, _RESHAPE])
    _capture(tmp_path, "after")
    result = _run("compare", "--dir", tmp_path / "records", "before", "after")
    assert result.returncode == 1
    assert "deletions, merges and splits: 2 before, 1 after, 1 only before" in result.stdout


def test_compare_refuses_a_damaged_or_exposed_capture(tmp_path):
    _capture(tmp_path, "before", years=[_YEAR])
    records = tmp_path / "records"
    trips, figures = (records / "before.trips").read_bytes(), (records / "before.figures").read_bytes()
    trip = _json(_TRIP).encode()

    def refused(message):
        result = _run("compare", "--dir", records, "before", "after")
        assert result.returncode == 2, (message, result.stdout)
        assert message in result.stderr
        assert "Traceback" not in result.stderr
        _assert_private(result.stdout + result.stderr)
        assert not list(records.glob("*.differences"))

    def write(name, content):
        path = records / name
        path.unlink(missing_ok=True)
        path.touch(0o600)
        path.write_bytes(content)
        return path

    write("after.figures", figures)
    for content, message in (
        (b"", "it is cut off"),
        (trips[:-1], "it is cut off"),
        (trips.replace(b"== complete 1 1 ==\n", b""), "row counts are missing or wrong"),
        (trips.replace(trip + b"\n", b""), "row counts are missing or wrong"),
        (trips.replace(b"== removed_or_reshaped ==\n", b""), "line 3 is not a row"),
        (trips + b"== complete 1 1 ==\n", "line 5 is not a section"),
        (trips.replace(trip, trip[:-1]), "line 2 is not a row"),
        (trips.replace(trip, b"[]"), "line 2 is not a row"),
        (trips.replace(b'"treatment"', b'"other"'), "line 2 is not a row"),
        (trips.replace(trip, trip + b"\n" + trip).replace(b"complete 1", b"complete 2"), "holds a row twice"),
        (trips.replace(b"Car", b"C\xff"), "not UTF-8"),
        (trips.replace(b'"expenses": [', f'"expenses": [{_json({**_EXPENSE, "notes": "x"})}, '.encode()),
         "line 2 is not a row"),
        (trips.replace(b'"purpose": null', b'"purpose": "x", "purpose": null'), "line 2 is not a row"),
    ):
        write("after.trips", content)
        refused(message)
    path = write("after.trips", trips)
    write("after.figures", figures.replace(b'"summary": [', b'"summary": [1, '))
    refused("line 2 is not a row")
    write("after.figures", figures)

    path.chmod(0o640)
    refused("closed to everyone else")
    path.unlink()
    path.symlink_to(records / "before.trips")
    refused("cannot read")
    path.unlink()
    os.mkfifo(path, 0o600)
    refused("not a regular file")
    write("after.trips", trips)
    records.chmod(0o750)
    refused("closed to everyone else")
    records.chmod(0o700)

    link = tmp_path / "link"
    link.symlink_to(records)
    for command in (("compare", "--dir", f"{link}/", "before", "after"),
                    ("trips", "--dir", link, "--name", "new", "--", *_source(tmp_path, "end 0"))):
        result = _run(*command)
        assert result.returncode == 2
        assert "a directory that is not a link" in result.stderr
    assert sorted(path.name for path in records.iterdir()) == [
        "after.figures", "after.trips", "before.figures", "before.trips"]


def test_an_unexpected_error_is_a_failure_and_shows_no_data(tmp_path):
    _capture(tmp_path, "before")
    records = tmp_path / "records"
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "compare", "--dir", str(records), "before", "before"],
        stdout=open("/dev/full", "w"), stderr=subprocess.PIPE, text=True, timeout=20)
    assert result.returncode == 2
    assert result.stderr == "error: stopped by an unexpected OSError\n"


def _trip_record():
    spec = importlib.util.spec_from_file_location("trip_record", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _summary_rows(content):
    sheet = load_workbook(io.BytesIO(content), read_only=True)["Summary"]
    return [_trip_record().summary_row(cells) for cells in sheet.iter_rows()]


def _typed_summary(rows):
    """A workbook of the given rows, each cell a value or a (value, number format)."""
    book = Workbook()
    sheet = book.active
    sheet.title = "Summary"
    for number, row in enumerate(rows, 1):
        for column, cell in enumerate(row, 1):
            value, number_format = cell if isinstance(cell, tuple) else (cell, "General")
            sheet.cell(number, column, value).number_format = number_format
    content = io.BytesIO()
    book.save(content)
    return content.getvalue()


_USD, _PERCENT = '"$"#,##0.00', "0.0%"


@pytest.mark.parametrize("business,total,headline,table", [
    # 12.35% is a tie, which 1.x rounded differently in the two places.
    (247, 2000, f"{247 / 2000 * 100.0:.1f}%", "12.4%"),
    (1, 3, "33.3%", "33.3%"),
    (0, 5, "0.0%", "0.0%"),
    (5, 5, "100.0%", "100.0%"),
])
def test_typed_shares_are_recorded_as_1x_wrote_them(business, total, headline, table):
    share = business / total * 100.0 / 100
    rows = _summary_rows(_typed_summary([
        ["Business share", (share, _PERCENT)],
        ["Car", 1.0, 2.0, (business / total, _PERCENT)],
    ]))
    assert rows == [["Business share", headline], ["Car", 1, 2, table]]


def test_only_headline_money_becomes_text():
    rows = _summary_rows(_typed_summary([
        ["Total deduction", (12345.5, _USD)],
        ["Jan", 3, 20.0, (0.725, '"$"#,##0.0000'), (14.5, _USD)],
        ["Car", 1.0, 0.0, 1.0, (0.72, _USD)],
        [],
        ["Total deduction", "--"],
        ["Business miles", 10.0],
    ]))
    assert rows == [
        ["Total deduction", "$12,345.50"],
        ["Jan", 3, 20, 0.725, 14.5],
        ["Car", 1, 0, 1, 0.72],
        [],
        ["Total deduction", "--"],
        ["Business miles", 10],
    ]


def test_a_real_change_in_a_typed_figure_is_still_found(tmp_path):
    def year(total, share):
        rows = [["Annual Mileage Report: 2026"], [], ["Business share", (share, _PERCENT)],
                ["Total deduction", (total, _USD)]]
        return {**_YEAR, "summary": _summary_rows(_typed_summary(rows))}

    old = {**_YEAR, "summary": [["Annual Mileage Report: 2026"], [], ["Business share", "80.0%"],
                                ["Total deduction", "$1,234.56"]]}
    _capture(tmp_path, "before", years=[old])
    _capture(tmp_path, "same", years=[year(1234.56, 0.8)])
    _capture(tmp_path, "after", years=[year(1234.57, 0.801)])
    records = tmp_path / "records"
    assert _run("compare", "--dir", records, "before", "same").returncode == 0
    changed = _run("compare", "--dir", records, "before", "after")
    assert changed.returncode == 1, changed.stderr
    assert "Total deduction: 1" in changed.stdout and "Business share: 1" in changed.stdout
