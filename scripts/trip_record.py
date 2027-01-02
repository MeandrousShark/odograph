#!/usr/bin/env python3
"""Capture what an upgrade must keep, and compare two captures.

    scripts/trip_record.py trips --dir DIR --name NAME -- COMMAND...
    scripts/trip_record.py figures --dir DIR --name NAME -- COMMAND...
    scripts/trip_record.py compare --dir DIR BEFORE AFTER

`trips` records every trip with its linked expenses, and every deletion, merge
and split of one. COMMAND runs psql as the database superuser:

    docker compose exec -T db psql -U mileage -d mileage
    podman-compose exec -T db psql -U mileage -d mileage
    podman exec -i DB_CONTAINER psql -U mileage -d mileage

`figures` records the annual report's Summary sheet for every enabled account
and every year with a trip. COMMAND runs a program in the app under test:

    docker compose exec -T app
    podman-compose exec -T app
    podman exec -i APP_CONTAINER

Use the `podman exec` forms for quadlets. COMMAND prints personal data for this
script to read. The output of `exec` in a running container is in no log, but
everything a one-off container prints goes to its log, which the journal keeps
even with `--rm`. When the app cannot be running, turn that log off. For
Compose, put this line in no-log.yaml:

    services: {app: {logging: {driver: none}}}

and use one of these, with `-f` for any other Compose file the install has:

    docker compose -f compose.yaml -f no-log.yaml run --rm --no-deps -T app
    podman-compose -f compose.yaml -f no-log.yaml run --rm --no-deps -T app
    podman run --rm -i --log-driver none APP_OPTIONS IMAGE

APP_OPTIONS are the network, environment and secrets the app's quadlet sets.

`compare` reads the captures named BEFORE and AFTER, prints the number of
differences per field and lists each one in DIR.

Every field a person can set on a trip or a linked expense is compared, with
the trip's distances. Left out are what the app works out for itself (geometry,
gaps, snapping state, detector version), row times, whether a person or a rule
set the category, and dismissed warnings. Expenses on no trip appear only in
the figures. Percentages and headline money are recorded as the text 1.x
reports hold, whatever type the app under test stores, so captures from 1.x and
2.0 compare.

The files hold personal data. DIR and the files must belong to the user running
this and be closed to everyone else, and none may be a link. Links in the path
above DIR are followed. No file is ever overwritten or deleted. Trip ids are
written nowhere else. When COMMAND fails, what it printed as errors goes to a
file in DIR too.

Exit status: 0 done, or nothing differs; 1 differences found; 2 failed; 3 the
database is older than any this script reads.
"""
from __future__ import annotations

import argparse
import inspect
import json
import os
import re
import stat
import subprocess
import sys
from collections import Counter
from itertools import zip_longest
from pathlib import Path

NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")

TRIP_SECTION = "trip_record"
RESHAPE_SECTION = "removed_or_reshaped"
YEAR_SECTION = "account_years"

# The sections of each kind of capture, and the fields of every row in them.
CAPTURES = {
    "trips": {
        TRIP_SECTION: {
            "account_id", "account", "device_id", "device", "trip_id", "started_at", "ended_at", "category",
            "purpose", "notes", "vehicle_id", "vehicle", "exclusion", "start_label", "end_label",
            "start_place_id", "end_place_id", "expenses", "distance_m", "displayed_distance_m"},
        RESHAPE_SECTION: {
            "account_id", "account", "device_id", "device", "kind", "range_start", "range_end", "point_id",
            "point_at"},
    },
    "figures": {YEAR_SECTION: {"account_id", "timezone", "year", "summary"}},
}
EXPENSE_FIELDS = {"expense_id", "incurred_on", "category", "amount", "treatment", "vehicle_id", "notes"}

LEDGER_SQL = """
SELECT 'migration ' || version FROM public.schema_migrations ORDER BY version;
SELECT 'end ' || count(*) FROM public.schema_migrations;
"""

SCHEMA_52_SQL = """
SELECT 'trip ' || json_build_object(
    'account_id', t.account_id,
    'account', a.email,
    'device_id', t.tracking_device_id,
    'device', d.label,
    'trip_id', t.id,
    'started_at', t.started_at,
    'ended_at', t.ended_at,
    'category', t.category,
    'purpose', t.purpose,
    'notes', t.notes,
    'vehicle_id', t.vehicle_id,
    'vehicle', v.name,
    'exclusion', t.exclusion,
    'start_label', t.start_label,
    'end_label', t.end_label,
    'start_place_id', t.start_place_id,
    'end_place_id', t.end_place_id,
    'expenses', (
        SELECT coalesce(json_agg(json_build_object(
            'expense_id', e.id, 'incurred_on', e.incurred_on, 'category', e.category, 'amount', e.amount,
            'treatment', e.treatment, 'vehicle_id', e.vehicle_id, 'notes', e.notes
        ) ORDER BY e.id), '[]')
        FROM public.expenses e WHERE e.account_id = t.account_id AND e.trip_id = t.id),
    'distance_m', t.distance_m,
    'displayed_distance_m', coalesce(t.distance_snapped_m, t.distance_m))
FROM public.trips t
LEFT JOIN public.accounts a ON a.id = t.account_id
LEFT JOIN public.tracking_devices d ON d.account_id = t.account_id AND d.id = t.tracking_device_id
LEFT JOIN public.vehicles v ON v.account_id = t.account_id AND v.id = t.vehicle_id
ORDER BY t.account_id, t.started_at, t.tracking_device_id, t.id;

SELECT 'reshape ' || json_build_object(
    'account_id', o.account_id,
    'account', a.email,
    'device_id', o.tracking_device_id,
    'device', d.label,
    'kind', o.kind,
    'range_start', o.range_start,
    'range_end', o.range_end,
    'point_id', o.point_id,
    'point_at', p.recorded_at)
FROM public.trip_boundary_overrides o
LEFT JOIN public.accounts a ON a.id = o.account_id
LEFT JOIN public.tracking_devices d ON d.account_id = o.account_id AND d.id = o.tracking_device_id
LEFT JOIN public.points p ON p.account_id = o.account_id AND p.id = o.point_id
ORDER BY o.account_id, o.tracking_device_id, coalesce(o.range_start, p.recorded_at), o.kind, o.id;

SELECT 'end ' || ((SELECT count(*) FROM public.trips)
    + (SELECT count(*) FROM public.trip_boundary_overrides));
"""

# Newest first. A database is read by the first query whose migration its
# ledger holds. A migration that changes how these facts are stored adds the
# query for its own number, printing the fields in CAPTURES.
QUERIES = ((52, SCHEMA_52_SQL),)

# A row security policy that would hide rows is an error here, and nothing can
# be written.
SESSION_SQL = """
BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL row_security = off;
SET LOCAL client_encoding = 'UTF8';
SET LOCAL timezone = 'UTC';
SET LOCAL datestyle = 'ISO';
SET LOCAL extra_float_digits = 1;
"""


def summary_row(cells):
    """One Summary row's values, without trailing blanks. 2.0 stores some figures as formatted
    numbers where 1.x stored text, so those are written as 1.x wrote them."""
    from decimal import Decimal

    while cells and cells[-1].value is None:
        cells = cells[:-1]
    # A headline figure sits alone beside its label. 1.x wrote table money as numbers.
    headline = len(cells) == 2
    values = []
    for cell in cells:
        value = cell.value
        if isinstance(value, (int, float)):
            if cell.number_format == "0.0%":
                # 1.x rounded the headline share as a float and a table's share as a decimal.
                percent = value * 100 if headline else Decimal(repr(float(value))) * 100
                value = f"{percent:.1f}%"
            elif headline and cell.number_format == '"$"#,##0.00':
                value = f"${value:,.2f}"
        values.append(value)
    return values


# Runs in the app image. The report's own preparation makes the workbook, with
# its account check, and only the Summary sheet is read back.
FIGURES_PROGRAM = inspect.getsource(summary_row) + '''
import asyncio
import io
import json
from types import SimpleNamespace

from openpyxl import load_workbook

from app.account_context import AccountPool, AccountPrincipal, account_id, control_connection
from app.account_settings import load_account_settings
from app.account_work import report_account_work
from app.application_roles import application_role_pools
from app.capacity import AdmissionManager
from app.config import Config
from app.preparation import PreparationOperation
from app.report_preparation import prepare_report


async def summary(cfg, capacity, pools, pool, year):
    principal = pool.principal
    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(config=cfg)),
        state=SimpleNamespace(principal=principal, account_pool=pool, config=cfg),
        session={}, url=SimpleNamespace(path=f"/report/{year}/export"))
    body = bytearray()

    async def send(message):
        body.extend(message.get("body", b""))

    async with capacity.operation("foreground", principal=principal):
        spool = getattr(cfg, "preparation_spool_dir", "")
        async with PreparationOperation(spool_root=spool) as operation:
            request.state._preparation = operation

            async def prepare():
                async with report_account_work(pools.control, principal) as conn:
                    request.state._report_control_connection = conn
                    try:
                        user = {"id": principal.account_id}
                        response = await prepare_report(request, user, "annual_xlsx", year=year)
                        await response({}, None, send)
                    finally:
                        await operation.close()

            await operation.perform(prepare)
    book = load_workbook(io.BytesIO(bytes(body)), read_only=True)
    return [summary_row(cells) for cells in book["Summary"].iter_rows()]


async def main():
    cfg = Config.from_env()
    capacity = AdmissionManager(cfg)
    count = 0
    async with application_role_pools(cfg.database_url) as pools:
        async with control_connection(pools.control) as conn:
            cur = await conn.execute(
                "SELECT id, is_enabled, auth_version FROM accounts WHERE is_enabled ORDER BY id")
            accounts = await cur.fetchall()
        for binding in accounts:
            pool = AccountPool(pools.runtime, AccountPrincipal(*binding))
            # The report puts a trip in the year Python's zone rules give, which
            # can differ from the database's.
            async with pool.connection() as conn:
                timezone = (await load_account_settings(conn)).display_tz
                cur = await conn.execute(
                    "SELECT started_at FROM trips WHERE account_id = %s", (account_id(conn),))
                years = {started_at.astimezone(timezone).year for started_at, in await cur.fetchall()}
            for year in sorted(years):
                rows = await summary(cfg, capacity, pools, pool, year)
                print("year", json.dumps({"account_id": binding[0], "timezone": timezone.key, "year": year,
                                          "summary": rows}))
                count += 1
    print("end", count)


asyncio.run(main())
'''


class RecordError(Exception):
    def __init__(self, message: str, status: int = 2):
        super().__init__(message)
        self.status = status


class Records:
    """The capture directory, opened once. Every file is reached from that
    descriptor, so a path that changes later cannot redirect one."""

    def __init__(self, path: str, create: bool):
        # A trailing slash would make the open below follow a link.
        self.path = str(Path(path))
        try:
            if create:
                try:
                    os.mkdir(self.path, 0o700)
                except FileExistsError:
                    pass
            self.descriptor = os.open(self.path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        except OSError as exc:
            raise RecordError(f"cannot open {self.path} as a directory that is not a link: {exc.strerror}") from None
        self.check_private(self.descriptor, self.path)

    @staticmethod
    def check_private(descriptor: int, path: str) -> None:
        status = os.fstat(descriptor)
        if status.st_uid != os.geteuid() or stat.S_IMODE(status.st_mode) & 0o077:
            raise RecordError(f"{path} must belong to you and be closed to everyone else (chmod go= {path})")

    def path_of(self, name: str) -> str:
        return os.path.join(self.path, name)

    def exists(self, name: str) -> bool:
        try:
            os.stat(name, dir_fd=self.descriptor, follow_symlinks=False)
        except FileNotFoundError:
            return False
        except OSError as exc:
            raise RecordError(f"cannot read {self.path_of(name)}: {exc.strerror}") from None
        return True

    def require_new(self, name: str) -> None:
        if self.exists(name):
            raise RecordError(f"{self.path_of(name)} already exists; choose another name")

    def read(self, name: str) -> str:
        path = self.path_of(name)
        try:
            # Without O_NONBLOCK, opening a named pipe would wait for a writer.
            descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                                 dir_fd=self.descriptor)
            with os.fdopen(descriptor, "rb") as source:
                if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                    raise RecordError(f"{path} is not a regular file")
                self.check_private(descriptor, path)
                return source.read().decode()
        except OSError as exc:
            raise RecordError(f"cannot read {path}: {exc.strerror}") from None
        except UnicodeDecodeError:
            raise RecordError(f"{path} is damaged: it is not UTF-8 text") from None

    def publish(self, name: str, content: bytes) -> str:
        """Write a new file that appears whole or not at all."""
        temporary = f".{os.urandom(8).hex()}.partial"
        path = self.path_of(name)
        try:
            descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                                 0o600, dir_fd=self.descriptor)
            try:
                with os.fdopen(descriptor, "wb") as output:
                    output.write(content)
                    output.flush()
                    os.fsync(descriptor)
                # Unlike a rename, a link never replaces a file.
                os.link(temporary, name, src_dir_fd=self.descriptor, dst_dir_fd=self.descriptor,
                        follow_symlinks=False)
            finally:
                os.unlink(temporary, dir_fd=self.descriptor)
            os.fsync(self.descriptor)
        except FileExistsError:
            raise RecordError(f"{path} already exists; choose another name") from None
        except OSError as exc:
            raise RecordError(f"cannot write {path}: {exc.strerror}") from None
        return path


def run_command(records: Records, capture: str, command: list[str], text: str,
                kinds: tuple[str, ...]) -> list[tuple[str, str]]:
    """Give the command `text` on stdin and return its marked lines. Lines a
    Compose frontend adds are skipped. A last line that is missing, cut
    off or has another count means that rows were lost."""
    try:
        result = subprocess.run(command, input=text.encode(), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except OSError as exc:
        raise RecordError(f"could not run {command[0]}: {exc.strerror}") from None
    lines = []
    try:
        *whole, _ = result.stdout.decode().split("\n")
        for line in whole:
            kind, _, value = line.rstrip("\r").partition(" ")
            if kind in (*kinds, "end"):
                lines.append((kind, value))
        complete = bool(lines) and lines[-1] == ("end", str(len(lines) - 1))
    except UnicodeDecodeError:
        complete = False
    if result.returncode != 0 or not complete:
        problem = (f"the command failed (exit {result.returncode})" if result.returncode != 0
                   else "the command's output is incomplete")
        # An error can quote a row, so it is never repeated here.
        if result.stderr:
            number = 1
            while records.exists(f"{capture}.error-{number}"):
                number += 1
            problem += f"; its messages are in {records.publish(f'{capture}.error-{number}', result.stderr)}"
        raise RecordError(problem)
    return lines[:-1]


def last_line(rows: dict[str, list]) -> str:
    return f"== complete {' '.join(str(len(section)) for section in rows.values())} =="


def parse_capture(path: str, kind: str, text: str) -> dict[str, list[dict]]:
    """The rows of each section. A capture that is cut off, or holds anything
    but whole rows with the expected fields, is refused."""
    def damaged(reason: str) -> RecordError:
        return RecordError(f"{path} is damaged: {reason}")

    *lines, rest = text.split("\n")
    if rest or not lines:
        raise damaged("it is cut off")
    expected = CAPTURES[kind]
    rows: dict[str, list[dict]] = {}
    section = None
    for number, line in enumerate(lines[:-1], 1):
        if line.startswith("== "):
            section = line[3:-3]
            if section not in expected or section in rows or line != f"== {section} ==":
                raise damaged(f"line {number} is not a section it can hold")
            rows[section] = []
            continue
        try:
            row = json.loads(line, object_pairs_hook=unique_fields)
        except (ValueError, RecursionError):
            row = None
        if section is None or not valid_row(row, expected[section]):
            raise damaged(f"line {number} is not a row it can hold")
        rows[section].append(row)
    if list(rows) != list(expected) or lines[-1] != last_line(rows):
        raise damaged("its row counts are missing or wrong")
    for ids in (("account_id", "trip_id"), ("account_id", "year")):
        keys = [tuple(row[field] for field in ids) for section in rows.values() for row in section
                if ids[1] in row]
        if len(set(keys)) != len(keys):
            raise damaged("it holds a row twice")
    return rows


def unique_fields(pairs: list[tuple[str, object]]) -> dict:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError
    return fields


def valid_row(row: object, fields: set[str]) -> bool:
    if not isinstance(row, dict) or set(row) != fields:
        return False
    if not all(type(row[field]) is int for field in ("account_id", "trip_id", "year") if field in fields):
        return False
    expenses = row.get("expenses", [])
    summary = row.get("summary", [])
    return (isinstance(expenses, list) and isinstance(summary, list)
            and all(isinstance(expense, dict) and set(expense) == EXPENSE_FIELDS
                    and type(expense["expense_id"]) is int for expense in expenses)
            and len({expense["expense_id"] for expense in expenses}) == len(expenses)
            and all(isinstance(cells, list) for cells in summary))


def publish_capture(records: Records, name: str, kind: str, rows: dict[str, list[str]]) -> str:
    lines = [line for section, values in rows.items() for line in (f"== {section} ==", *values)]
    text = "".join(f"{line}\n" for line in (*lines, last_line(rows)))
    parse_capture("the capture", kind, text)
    return records.publish(f"{name}.{kind}", text.encode())


def capture_trips(records: Records, name: str, command: list[str]) -> None:
    capture = f"{name}.trips"
    records.require_new(capture)
    psql = [*command, "-X", "-q", "-A", "-t", "-v", "ON_ERROR_STOP=1"]
    ledger = {int(value) for _, value in run_command(
        records, capture, psql, SESSION_SQL + LEDGER_SQL + "COMMIT;\n", ("migration",))}
    query = next((sql for migration, sql in QUERIES if migration in ledger), None)
    if query is None:
        raise RecordError(f"the database is older than schema {QUERIES[-1][0]}, the oldest this script reads", 3)
    rows = run_command(records, capture, psql, SESSION_SQL + query + "COMMIT;\n", ("trip", "reshape"))
    trips = [value for kind, value in rows if kind == "trip"]
    reshapes = [value for kind, value in rows if kind == "reshape"]
    path = publish_capture(records, name, "trips", {TRIP_SECTION: trips, RESHAPE_SECTION: reshapes})
    print(f"captured {len(trips)} trips and {len(reshapes)} deletions, merges and splits in {path}")


def capture_figures(records: Records, name: str, command: list[str]) -> None:
    capture = f"{name}.figures"
    records.require_new(capture)
    rows = run_command(records, capture, [*command, "python", "-"], FIGURES_PROGRAM, ("year",))
    path = publish_capture(records, name, "figures", {YEAR_SECTION: [value for _, value in rows]})
    print(f"captured the figures of {len(rows)} account years in {path}")


def trip_fields(row: dict) -> dict:
    """The trip with each field of each linked expense beside its own."""
    fields = {field: value for field, value in row.items() if field != "expenses"}
    for expense in row["expenses"]:
        for field in expense:
            if field != "expense_id":
                fields[f"expense {field}", str(expense["expense_id"])] = expense[field]
    return fields


def reshape_rows(rows: list[dict]) -> dict[str, dict]:
    copies: Counter[str] = Counter()
    numbered = {}
    for row in rows:
        line = json.dumps(row, ensure_ascii=False)
        copies[line] += 1
        numbered[line if copies[line] == 1 else f"{line} ({copies[line]})"] = {}
    return numbered


def summary_figures(rows: list[list]) -> dict[tuple[str, str, int], object]:
    """The Summary sheet as {(field, row name, copy): value}. Blank rows separate its
    blocks: the title, the headline figures, then tables and lists of
    sentences under a heading."""
    blocks: list[list[list]] = [[]]
    for row in rows:
        if row:
            blocks[-1].append(row)
        elif blocks[-1]:
            blocks.append([])
    figures: dict[tuple[str, str, int], object] = {}

    def add(field: str, name: str, value: object) -> None:
        copy = 1
        while (field, name, copy) in figures:
            copy += 1
        figures[field, name, copy] = value

    for label, *values in blocks[1] if len(blocks) > 1 else []:
        add(label, "", values)
    for block in blocks[2:]:
        heading, columns = None, None
        for row in block:
            if columns is not None:
                for column, value in zip_longest(columns[1:], row[1:]):
                    add(f"{heading}: {column}", str(row[0]), value)
            elif len(row) > 1:
                heading, columns = heading or row[0], row
            elif heading is None:
                heading = row[0]
            else:
                figures.setdefault((heading, "", 1), []).append(row[0])
    return figures


def comparable(kind: str, rows: dict[str, list[dict]]) -> dict[str, dict[str, dict]]:
    """Rows by title and by a name that pairs them across two captures."""
    if kind == "trips":
        return {
            "trips": {f"account {row['account_id']} trip {row['trip_id']}": trip_fields(row)
                      for row in rows[TRIP_SECTION]},
            "deletions, merges and splits": reshape_rows(rows[RESHAPE_SECTION]),
        }
    return {"account years": {
        f"account {row['account_id']} year {row['year']}": {
            ("Time zone", "", 1): row["timezone"], **summary_figures(row["summary"])}
        for row in rows[YEAR_SECTION]}}


def compare_rows(title: str, before: dict, after: dict, details: list[str]) -> bool:
    lost = [key for key in before if key not in after]
    added = [key for key in after if key not in before]
    details += [f"{title}: only before: {key}" for key in lost]
    details += [f"{title}: only after: {key}" for key in added]
    fields: Counter[str] = Counter()
    changed = 0
    for key, old in before.items():
        new = after.get(key, old)
        changed += old != new
        for field in dict.fromkeys([*old, *new]):
            values = [json.dumps(side[field], ensure_ascii=False) if field in side else "absent"
                      for side in (old, new)]
            if values[0] == values[1]:
                continue
            label, row, copy = (*field, 1)[:3] if isinstance(field, tuple) else (field, "", 1)
            row += f" copy {copy}" if copy > 1 else ""
            fields[label] += 1
            details.append(f"{title}: {key}: {label}{f' [{row}]' if row else ''}: {values[0]} -> {values[1]}")
    print(f"{title}: {len(before)} before, {len(after)} after, {len(lost)} only before, "
          f"{len(added)} only after, {changed} changed")
    for label, count in sorted(fields.items()):
        print(f"  {label}: {count}")
    return bool(lost or added or fields)


def compare(records: Records, before: str, after: str) -> int:
    report = f"{before}-to-{after}.differences"
    records.require_new(report)
    pairs = []
    for kind in CAPTURES:
        names = [f"{name}.{kind}" for name in (before, after)]
        missing = [name for name in names if not records.exists(name)]
        if len(missing) == 2:
            continue
        if missing:
            raise RecordError(f"{records.path_of(missing[0])} does not exist, so the {kind} cannot be compared")
        pairs.append([comparable(kind, parse_capture(records.path_of(name), kind, records.read(name)))
                      for name in names])
    if not pairs:
        raise RecordError(f"no captures named {before} and {after} in {records.path}")
    details: list[str] = []
    found = False
    for old, new in pairs:
        for title in old:
            found |= compare_rows(title, old[title], new[title], details)
    path = records.publish(report, "".join(f"{line}\n" for line in details or ["no differences"]).encode())
    print(f"details: {path}")
    return 1 if found else 0


def capture_name(value: str) -> str:
    if not NAME.fullmatch(value):
        raise argparse.ArgumentTypeError("a name holds letters, digits, dots, dashes and underscores")
    return value


def main(argv: list[str]) -> int:
    command: list[str] = []
    if "--" in argv:
        split = argv.index("--")
        argv, command = argv[:split], argv[split + 1:]
    parser = argparse.ArgumentParser(
        prog="trip_record.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    modes = parser.add_subparsers(dest="mode", required=True)
    for mode in ("trips", "figures"):
        capture = modes.add_parser(mode, usage=f"trip_record.py {mode} --dir DIR --name NAME -- COMMAND...")
        capture.add_argument("--dir", required=True)
        capture.add_argument("--name", required=True, type=capture_name)
    comparison = modes.add_parser("compare")
    comparison.add_argument("--dir", required=True)
    comparison.add_argument("before", type=capture_name)
    comparison.add_argument("after", type=capture_name)
    args = parser.parse_args(argv)
    if (args.mode == "compare") == bool(command):
        parser.error("trips and figures need a command after --, and compare takes none")
    try:
        records = Records(args.dir, create=args.mode != "compare")
        if args.mode == "compare":
            status = compare(records, args.before, args.after)
        else:
            capture = capture_trips if args.mode == "trips" else capture_figures
            capture(records, args.name, command)
            status = 0
        sys.stdout.flush()
        return status
    except RecordError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return exc.status
    except (Exception, KeyboardInterrupt) as exc:
        # The message or a traceback could hold a row.
        print(f"error: stopped by an unexpected {type(exc).__name__}", file=sys.stderr)
        # What is left in the buffer could fail again at exit, with another status.
        os.dup2(os.open(os.devnull, os.O_WRONLY), 1)
        return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
