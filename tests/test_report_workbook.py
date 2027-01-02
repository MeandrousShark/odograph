"""Cell types and formats of the annual and range report workbooks."""
from __future__ import annotations

import io
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from openpyxl import load_workbook

import test_streamed_reports
from app.expenses import build_expense_report
from app.export import HEADERS, to_csv, to_range_report_xlsx, to_report_xlsx, to_xlsx
from app.rates import YearRate
from app.report import build_annual_report, build_range_report
from test_streamed_reports import normalize, populated

pytestmark = pytest.mark.unit

TZ = ZoneInfo("America/New_York")
RATES = {2026: YearRate(0.7, 0.8, 7)}
USD = '"$"#,##0.00'
MI = 1609.344
DEDUCTION = HEADERS.index("Deduction ($)")


def _trip(i: int, miles: float, *, category="business", exclusion=None, start=None) -> dict:
    start = start or datetime(2026, 1, 5, 12, tzinfo=TZ) + timedelta(days=i * 5)
    return dict(
        id=i, vehicle_id=2, vehicle_name="Straße", started_at=start.astimezone(timezone.utc),
        ended_at=(start + timedelta(minutes=20)).astimezone(timezone.utc),
        distance_m=miles * MI, display_distance_m=miles * MI, category=category, exclusion=exclusion,
        purpose="visit", purpose_nonblank=True, notes="", has_gap=False, snap_status="ok",
        source="detected", start_lat=2.0, start_lon=3.0, end_lat=2.1, end_lon=3.1,
    )


# Fractions of a cent on every row, so rounding each row would change the sum.
TRIPS = [_trip(i, 10.0033 + i * 0.13237) for i in range(60)] + [
    _trip(60, 30.0, category="personal"),
    _trip(61, 5.0, exclusion="not_deductible"),
    _trip(62, 7.0, exclusion="not_my_vehicle"),
    _trip(63, 3.0, category="unclassified"),
    # Already January 2027 in UTC.
    _trip(64, 1.0, start=datetime(2026, 12, 31, 23, 30, tzinfo=TZ)),
]
EXPENSES = [dict(
    id=1, vehicle_id=2, vehicle_name="Straße", incurred_on=date(2026, 6, 1), category="fuel",
    amount=Decimal("1234.50"), treatment="business_use_allocated", notes=None,
)]


def _annual(trips=TRIPS, rates=RATES):
    report = build_annual_report(trips, rates, TZ, 2026)
    comparison = build_expense_report(2026, trips, EXPENSES, [], rates, TZ)
    raw = to_report_xlsx(report, trips, rates, TZ, None, comparison, EXPENSES)
    return report, comparison.comparisons, load_workbook(io.BytesIO(raw))


def _range(trips=TRIPS):
    report = build_range_report(trips, RATES, TZ, date(2026, 1, 1), date(2026, 12, 31))
    return report, load_workbook(io.BytesIO(to_range_report_xlsx(report, trips, RATES, TZ)))


def _row(ws, label: str):
    return next(row for row in ws.iter_rows() if row[0].value == label)


def _typed(cell, value, number_format) -> None:
    assert (cell.data_type, cell.number_format) == ("n", number_format), cell.coordinate
    assert cell.value == pytest.approx(value), cell.coordinate


def _assert_headline(ws, report) -> None:
    _typed(_row(ws, "Business share")[1], report.business_pct / 100, "0.0%")
    assert 0 < _row(ws, "Business share")[1].value < 1
    _typed(_row(ws, "Total deduction")[1], round(report.total_deduction, 2), USD)
    month = _row(ws, "Jan")
    _typed(month[3], 0.7, '"$"#,##0.0000')
    _typed(month[4], round(report.months[0].deduction, 2), USD)
    _typed(_row(ws, "Straße")[4], round(report.by_vehicle[0].deduction, 2), USD)


def test_annual_summary_money_and_percentages_are_formatted_numbers():
    report, (line,), book = _annual()
    ws = book["Summary"]
    _assert_headline(ws, report)

    header = _row(ws, "Vehicle")
    column = {cell.value: index for index, cell in enumerate(header)}
    comparison = next(row for row in ws.iter_rows(min_row=header[0].row + 1) if row[0].value == "Straße")
    _typed(comparison[column["Business use"]], float(line.business_pct), "0.0%")
    assert 0 < comparison[column["Business use"]].value < 1
    for name, amount in (
        ("Shared expenses ($)", line.allocated_expenses), ("Fully business ($)", line.fully_business_expenses),
        ("Standard estimate ($)", line.standard_total), ("Actual estimate ($)", line.actual_total),
    ):
        _typed(comparison[column[name]], float(amount), USD)


def test_range_summary_money_and_percentages_are_formatted_numbers():
    report, book = _range()
    _assert_headline(book["Summary"], report)


def _dashes(*cells) -> None:
    for cell in cells:
        assert (cell.value, cell.data_type, cell.number_format) == ("--", "s", "General"), cell.coordinate


def test_summary_missing_figures_stay_dashes():
    ws = _annual([_trip(0, 10.0)], rates={})[2]["Summary"]
    vehicle, comparison = (row for row in ws.iter_rows() if row[0].value == "Straße" and row[1].value is not None)
    _dashes(_row(ws, "Total deduction")[1], *_row(ws, "Jan")[3:5], vehicle[4], comparison[7])

    # Expenses on a vehicle that drove nothing leave no share to work out.
    ws = _annual([])[2]["Summary"]
    comparison = _row(ws, "Straße")
    _dashes(_row(ws, "Business share")[1], comparison[3], comparison[8])


@pytest.mark.parametrize("build", [lambda: _annual()[::2], _range], ids=["annual", "range"])
def test_trips_sheet_has_dates_unrounded_deductions_and_exclusion_labels(build):
    report, book = build()
    ws = book["Trips"]
    assert [cell.value for cell in ws[1]] == list(HEADERS)
    rows = list(ws.iter_rows(min_row=2, max_row=ws.max_row - 1))
    assert len(rows) == len(TRIPS)

    for trip, row in zip(TRIPS, rows):
        cell = row[HEADERS.index("Date")]
        assert (cell.data_type, cell.number_format) == ("d", "yyyy-mm-dd")
        assert cell.value.date() == trip["started_at"].astimezone(TZ).date()
    assert rows[-1][0].value == datetime(2026, 12, 31)

    labels = [row[HEADERS.index("Exclusion")].value for row in rows[60:64]]
    assert labels == [None, "My vehicle, someone else drove", "Not one of my vehicles", None]

    deductions = [row[DEDUCTION] for row in rows if row[DEDUCTION].value not in (None, "")]
    assert len(deductions) == 61
    assert all((cell.data_type, cell.number_format) == ("n", USD) for cell in deductions)
    assert deductions[0].value == pytest.approx(10.0033 * 0.7, abs=1e-12)
    total = sum(cell.value for cell in deductions)
    assert total == pytest.approx(report.total_deduction, abs=1e-9)
    assert round(total, 2) == ws.cell(ws.max_row, DEDUCTION + 1).value
    assert round(total, 2) == _row(book["Summary"], "Total deduction")[1].value
    assert abs(sum(round(cell.value, 2) for cell in deductions) - total) > 0.005

    assert ws.column_dimensions["A"].width == 12
    assert ws.column_dimensions["P"].width == 16


@pytest.mark.parametrize("kind", ["annual_xlsx", "range_xlsx"])
def test_streamed_report_workbook_matches_with_exclusions(tmp_path, monkeypatch, kind):
    monkeypatch.setitem(test_streamed_reports.NAMES, 2, "Straße")
    renderer, reservation = populated(tmp_path, TRIPS, [], [], kind)
    try:
        actual = renderer.budget.path(renderer.render()["path"]).read_bytes()
    finally:
        renderer.close(); reservation.release()
    sheet = load_workbook(io.BytesIO(actual))["Trips"]
    assert sheet["A2"].data_type == "d"
    assert sheet.cell(63, HEADERS.index("Exclusion") + 1).value == "My vehicle, someone else drove"
    if kind == "annual_xlsx":
        report = build_annual_report(TRIPS, RATES, TZ, 2026)
        expected = to_report_xlsx(
            report, TRIPS, RATES, TZ, [], build_expense_report(2026, TRIPS, [], [], RATES, TZ), [])
    else:
        report = build_range_report(TRIPS, RATES, TZ, date(2026, 1, 1), date(2026, 12, 31))
        expected = to_range_report_xlsx(report, TRIPS, RATES, TZ)
    assert normalize(actual)[1] == normalize(expected)[1]


def test_generic_exports_keep_text_dates_codes_and_rounded_deductions():
    trips = [_trip(0, 10.0033), _trip(1, 5.0, exclusion="not_deductible")]
    assert to_csv(trips, RATES, TZ).decode() == (
        ",".join(HEADERS) + "\r\n"
        '2026-01-05,12:00,12:20,20m,"2.0000,3.0000","2.1000,3.1000",10.0,16.1,business,,Straße,visit,,,detected,7.0\r\n'
        '2026-01-10,12:00,12:20,20m,"2.0000,3.0000","2.1000,3.1000",5.0,8.0,business,not_deductible,Straße,visit,,,detected,\r\n'
    )
    ws = load_workbook(io.BytesIO(to_xlsx(trips, RATES, TZ)))["Trips"]
    rows = [[cell.value for cell in row] for row in ws.iter_rows(min_row=2, max_row=3)]
    assert rows == [
        ["2026-01-05", "12:00", "12:20", "20m", "2.0000,3.0000", "2.1000,3.1000", 10, 16.1,
         "business", None, "Straße", "visit", None, None, "detected", 7],
        ["2026-01-10", "12:00", "12:20", "20m", "2.0000,3.0000", "2.1000,3.1000", 5, 8,
         "business", "not_deductible", "Straße", "visit", None, None, "detected", None],
    ]
    assert (ws["A2"].data_type, ws["A2"].number_format) == ("s", "General")
    assert ws.column_dimensions["A"].width != 12
