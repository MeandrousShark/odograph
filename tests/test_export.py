"""Tests for CSV/XLSX export."""
from __future__ import annotations

import csv
import io
import os
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

import openpyxl
import pytest
from openpyxl import load_workbook
from openpyxl.utils.exceptions import IllegalCharacterError

from app.export import HEADERS, build_export_rows, to_csv, to_range_report_xlsx, to_report_xlsx, to_xlsx
from app.expenses import build_expense_report
from app.odometer import VehicleCoverage
from app.rates import YearRate
from app.report import build_annual_report, build_range_report

TZ = ZoneInfo("America/Los_Angeles")
RATES = {2026: YearRate(0.7250)}


def _trip(**overrides) -> dict:
    base = dict(
        started_at=datetime(2026, 6, 15, 15, 0, tzinfo=timezone.utc),  # 08:00 local
        ended_at=datetime(2026, 6, 15, 15, 30, tzinfo=timezone.utc),   # 08:30 local
        distance_m=1609.344,  # exactly 1 mile
        category="business",
        purpose="Meet client",
        notes="client visit",
        has_gap=False,
        source="detected",
        start_place_name="Home",
        start_lat=47.6, start_lon=-122.3,
        end_place_name=None,
        end_lat=47.7, end_lon=-122.2,
        vehicle_name=None,
    )
    base.update(overrides)
    # display_distance_m mirrors TRIP_COLUMNS' COALESCE(distance_snapped_m,
    # distance_m); default it to distance_m unless a test overrides it
    # explicitly to simulate a snapped distance differing from the raw one.
    base.setdefault("display_distance_m", base["distance_m"])
    return base


def test_deduction_only_on_business():
    business = build_export_rows([_trip(category="business")], RATES, TZ)[0]
    personal = build_export_rows([_trip(category="personal")], RATES, TZ)[0]
    unclassified = build_export_rows([_trip(category="unclassified")], RATES, TZ)[0]
    ded_idx = HEADERS.index("Deduction ($)")
    assert business[ded_idx] == round(0.725, 2)  # 1 mi at $0.725/mi
    assert personal[ded_idx] == ""
    assert unclassified[ded_idx] == ""


def test_exclusion_column_preserves_ledger_rows_and_blocks_deductions():
    trips = [
        _trip(purpose="Normal"),
        _trip(
            purpose="Other vehicle", category="business",
            exclusion="not_my_vehicle", distance_m=2 * 1609.344,
        ),
        _trip(
            purpose="Other driver", category="business",
            exclusion="not_deductible", distance_m=3 * 1609.344,
        ),
    ]
    rows = build_export_rows(trips, RATES, TZ)
    exclusion_idx = HEADERS.index("Exclusion")
    purpose_idx = HEADERS.index("Purpose")
    deduction_idx = HEADERS.index("Deduction ($)")

    assert [row[purpose_idx] for row in rows] == ["Normal", "Other vehicle", "Other driver"]
    assert [row[exclusion_idx] for row in rows] == ["", "not_my_vehicle", "not_deductible"]
    assert rows[0][deduction_idx] == round(0.725, 2)
    assert rows[1][deduction_idx] == ""
    assert rows[2][deduction_idx] == ""


def test_deduction_uses_midyear_second_half_rate():
    # A year with a mid-year change: a July trip must price at the H2 rate,
    # exercising that build_export_rows passes the trip's local month through.
    rates = {2026: YearRate(0.700, rate_h2_per_mi=0.750, h2_start_month=7)}
    july = _trip(
        started_at=datetime(2026, 7, 15, 15, 0, tzinfo=timezone.utc),  # Jul 15 local
        ended_at=datetime(2026, 7, 15, 15, 30, tzinfo=timezone.utc),
        distance_m=1609.344,
    )
    june = _trip(distance_m=1609.344)  # default started_at is Jun 15 local
    ded_idx = HEADERS.index("Deduction ($)")
    assert build_export_rows([july], rates, TZ)[0][ded_idx] == round(0.750, 2)
    assert build_export_rows([june], rates, TZ)[0][ded_idx] == round(0.700, 2)


def test_mi_km_conversion():
    row = build_export_rows([_trip(distance_m=1609.344 * 10)], RATES, TZ)[0]
    mi_idx, km_idx = HEADERS.index("Distance (mi)"), HEADERS.index("Distance (km)")
    assert row[mi_idx] == 10.0
    assert row[km_idx] == round(1609.344 * 10 / 1000.0, 1)
    assert isinstance(row[mi_idx], float)
    assert isinstance(row[km_idx], float)


def test_duration_uses_shared_display_format_without_changing_export_shape():
    row = build_export_rows([_trip()], RATES, TZ)[0]

    assert row[HEADERS.index("Duration")] == "30m"


def test_local_date_edge():
    # 2026-01-01 04:00 UTC is still 2025-12-31 20:00 in Los Angeles.
    trip = _trip(
        started_at=datetime(2026, 1, 1, 4, 0, tzinfo=timezone.utc),
        ended_at=datetime(2026, 1, 1, 4, 30, tzinfo=timezone.utc),
    )
    row = build_export_rows([trip], RATES, TZ)[0]
    date_idx = HEADERS.index("Date")
    assert row[date_idx] == "2025-12-31"


def test_fallback_chain_name_then_coords_then_dash():
    named = build_export_rows([_trip(start_place_name="Home")], RATES, TZ)[0]
    coords_only = build_export_rows([_trip(start_place_name=None)], RATES, TZ)[0]
    neither = build_export_rows(
        [_trip(start_place_name=None, start_lat=None, start_lon=None)], RATES, TZ
    )[0]
    start_idx = HEADERS.index("Start location")
    assert named[start_idx] == "Home"
    assert coords_only[start_idx] == "47.6000,-122.3000"
    assert neither[start_idx] == "--"


def test_export_keeps_full_reverse_geocoded_address():
    trip = _trip(
        start_place_name=None,
        start_address="123 Main St, Seattle, WA 98101",
    )
    row = build_export_rows([trip], RATES, TZ)[0]

    assert row[HEADERS.index("Start location")] == "123 Main St, Seattle, WA 98101"


def test_custom_label_and_saved_place_name_both_render_in_endpoint_columns():
    # build_export_rows only ever sees the already-resolved start_place_name/
    # end_place_name key -- TRIP_COLUMNS' COALESCE(start_label, saved-place
    # name) has already picked one by the time a trip dict reaches here, so a
    # custom label and a saved-place name exercise the exact same code path
    # at this boundary. A DB-tier test proves the COALESCE itself resolves
    # correctly from real columns; this pins that whichever value wins
    # reaches the Start/End location columns unchanged.
    label_only = _trip(start_place_name="Grandma's house", end_place_name="Trailhead parking")
    saved_place = _trip(start_place_name="Downtown Office", end_place_name="Warehouse")
    rows = build_export_rows([label_only, saved_place], RATES, TZ)
    start_idx, end_idx = HEADERS.index("Start location"), HEADERS.index("End location")
    assert rows[0][start_idx] == "Grandma's house"
    assert rows[0][end_idx] == "Trailhead parking"
    assert rows[1][start_idx] == "Downtown Office"
    assert rows[1][end_idx] == "Warehouse"


def test_endpoint_fallback_chain_exact_order_for_start_and_end():
    # Exports are the audit-facing surface, so the full name -> address ->
    # coordinate -> dash precedence is pinned exactly (not just spot-checked)
    # and for both endpoints, not just start.
    named = _trip(
        start_place_name="Driveway", start_address="123 Main St", start_lat=47.6, start_lon=-122.3,
        end_place_name="Corner store", end_address="456 Oak Ave", end_lat=47.7, end_lon=-122.2,
    )
    address_only = _trip(
        start_place_name=None, start_address="123 Main St", start_lat=47.6, start_lon=-122.3,
        end_place_name=None, end_address="456 Oak Ave", end_lat=47.7, end_lon=-122.2,
    )
    coords_only = _trip(
        start_place_name=None, start_address=None, start_lat=47.6, start_lon=-122.3,
        end_place_name=None, end_address=None, end_lat=47.7, end_lon=-122.2,
    )
    neither = _trip(
        start_place_name=None, start_address=None, start_lat=None, start_lon=None,
        end_place_name=None, end_address=None, end_lat=None, end_lon=None,
    )
    rows = build_export_rows([named, address_only, coords_only, neither], RATES, TZ)
    start_idx, end_idx = HEADERS.index("Start location"), HEADERS.index("End location")

    assert rows[0][start_idx] == "Driveway"
    assert rows[0][end_idx] == "Corner store"
    assert rows[1][start_idx] == "123 Main St"
    assert rows[1][end_idx] == "456 Oak Ave"
    assert rows[2][start_idx] == "47.6000,-122.3000"
    assert rows[2][end_idx] == "47.7000,-122.2000"
    assert rows[3][start_idx] == "--"
    assert rows[3][end_idx] == "--"


def test_uses_snapped_distance_when_it_differs_from_raw():
    # A snapped trip: display_distance_m (from TRIP_COLUMNS' COALESCE)
    # differs from the noisier raw distance_m -- export must use the
    # snapped figure, matching what the trip list/summaries show.
    trip = _trip(distance_m=1700.0, display_distance_m=1609.344)  # snapped to exactly 1mi
    row = build_export_rows([trip], RATES, TZ)[0]
    mi_idx = HEADERS.index("Distance (mi)")
    assert row[mi_idx] == 1.0


def test_manual_trip_row():
    manual = _trip(
        source="manual", start_place_name=None, start_lat=None, start_lon=None,
        end_place_name=None, end_lat=None, end_lon=None,
    )
    row = build_export_rows([manual], RATES, TZ)[0]
    assert row[HEADERS.index("Source")] == "manual"
    assert row[HEADERS.index("Start location")] == "--"
    assert row[HEADERS.index("End location")] == "--"


def test_vehicle_column_present_and_populated():
    with_vehicle = build_export_rows([_trip(vehicle_name="Truck")], RATES, TZ)[0]
    without_vehicle = build_export_rows([_trip(vehicle_name=None)], RATES, TZ)[0]
    vehicle_idx = HEADERS.index("Vehicle")
    assert with_vehicle[vehicle_idx] == "Truck"
    assert without_vehicle[vehicle_idx] == ""


def test_purpose_is_distinct_from_notes():
    row = build_export_rows(
        [_trip(purpose="Site inspection", notes="Parking was difficult")], RATES, TZ
    )[0]
    assert row[HEADERS.index("Purpose")] == "Site inspection"
    assert row[HEADERS.index("Notes")] == "Parking was difficult"


def test_csv_round_trip():
    trips = [_trip(category="business"), _trip(category="personal", notes=None)]
    raw = to_csv(trips, RATES, TZ)
    reader = csv.reader(io.StringIO(raw.decode("utf-8")))
    rows = list(reader)
    assert rows[0] == list(HEADERS)
    assert len(rows) == 3  # header + 2 trips
    assert rows[1][HEADERS.index("Category")] == "business"
    assert rows[2][HEADERS.index("Notes")] == ""


def test_csv_carries_endpoint_label_and_dash_fallback():
    trips = [
        _trip(start_place_name="Grandma's house", end_place_name="Trailhead parking"),
        _trip(
            start_place_name=None, start_lat=None, start_lon=None,
            end_place_name=None, end_lat=None, end_lon=None,
        ),
    ]
    reader = csv.reader(io.StringIO(to_csv(trips, RATES, TZ).decode("utf-8")))
    rows = list(reader)
    start_idx, end_idx = HEADERS.index("Start location"), HEADERS.index("End location")
    assert rows[1][start_idx] == "Grandma's house"
    assert rows[1][end_idx] == "Trailhead parking"
    assert rows[2][start_idx] == "--"
    assert rows[2][end_idx] == "--"


def test_csv_label_with_comma_preserves_row_structure():
    # Parsed with the csv module (not substring-matched against the raw
    # bytes) so a comma inside a label can't be mistaken for a field
    # separator that split the row into the wrong number of columns.
    trip = _trip(start_place_name="Smith, Jones & Co")
    reader = csv.reader(io.StringIO(to_csv([trip], RATES, TZ).decode("utf-8")))
    rows = list(reader)
    assert len(rows[1]) == len(HEADERS)
    assert rows[1][HEADERS.index("Start location")] == "Smith, Jones & Co"


def test_csv_label_with_double_quote_round_trips():
    trip = _trip(start_place_name='The "Big" Warehouse')
    reader = csv.reader(io.StringIO(to_csv([trip], RATES, TZ).decode("utf-8")))
    rows = list(reader)
    assert len(rows[1]) == len(HEADERS)
    assert rows[1][HEADERS.index("Start location")] == 'The "Big" Warehouse'


def test_xlsx_opens_and_has_totals_row():
    trips = [_trip(category="business", distance_m=1609.344), _trip(category="personal")]
    raw = to_xlsx(trips, RATES, TZ)
    wb = load_workbook(io.BytesIO(raw))
    ws = wb.active
    header_row = [c.value for c in ws[1]]
    assert header_row == list(HEADERS)
    assert ws.max_row == 4  # header + 2 trips + totals
    totals_row = [c.value for c in ws[ws.max_row]]
    assert totals_row[0] == "Total"
    assert totals_row[HEADERS.index("Deduction ($)")] == round(0.725, 2)


def test_xlsx_totals_exclude_not_my_vehicle_but_keep_not_deductible_distance():
    trips = [
        _trip(category="business", distance_m=1609.344),
        _trip(category="business", exclusion="not_my_vehicle", distance_m=2 * 1609.344),
        _trip(category="business", exclusion="not_deductible", distance_m=3 * 1609.344),
    ]
    wb = load_workbook(io.BytesIO(to_xlsx(trips, RATES, TZ)))
    ws = wb.active
    totals = [cell.value for cell in ws[ws.max_row]]

    assert totals[HEADERS.index("Distance (mi)")] == 4.0
    assert totals[HEADERS.index("Deduction ($)")] == round(0.725, 2)


def test_xlsx_carries_endpoint_label_and_dash_fallback():
    trips = [
        _trip(start_place_name="Grandma's house", end_place_name="Trailhead parking"),
        _trip(
            start_place_name=None, start_lat=None, start_lon=None,
            end_place_name=None, end_lat=None, end_lon=None,
        ),
    ]
    wb = load_workbook(io.BytesIO(to_xlsx(trips, RATES, TZ)))
    ws = wb.active
    start_idx = HEADERS.index("Start location") + 1
    end_idx = HEADERS.index("End location") + 1
    assert ws.cell(2, start_idx).value == "Grandma's house"
    assert ws.cell(2, end_idx).value == "Trailhead parking"
    assert ws.cell(3, start_idx).value == "--"
    assert ws.cell(3, end_idx).value == "--"


def test_xlsx_label_with_newline_is_a_literal_cell_value():
    trip = _trip(start_place_name="Warehouse\nDock 4")
    wb = load_workbook(io.BytesIO(to_xlsx([trip], RATES, TZ)))
    ws = wb.active
    cell = ws.cell(2, HEADERS.index("Start location") + 1)
    assert cell.value == "Warehouse\nDock 4"
    assert cell.data_type == "s"  # plain string, not reinterpreted as a formula


def test_report_xlsx_trips_and_summary_deduction_totals_agree():
    # Sub-cent-fraction distances (irregular increments, not round mileage)
    # so that summing already-cent-rounded per-trip deductions drifts from
    # rounding the unrounded sum once -- the exact defect this guards
    # against. 60 trips is comfortably past the >=50 the drift needs to show
    # up reliably.
    trips = [
        _trip(
            category="business",
            distance_m=(10 + i * 0.13237) * 1609.344,
            started_at=datetime(2026, 6, 15, 15, i % 59, tzinfo=timezone.utc),
            ended_at=datetime(2026, 6, 15, 15, (i % 59) + 1, tzinfo=timezone.utc),
        )
        for i in range(60)
    ]
    report = build_annual_report(trips, RATES, TZ, 2026)
    raw = to_report_xlsx(report, trips, RATES, TZ)
    wb = load_workbook(io.BytesIO(raw))

    summary_cell = wb["Summary"]["B8"]
    assert (summary_cell.data_type, summary_cell.number_format) == ("n", '"$"#,##0.00')
    summary_total = summary_cell.value
    trips_ws = wb["Trips"]
    trips_total = trips_ws.cell(trips_ws.max_row, HEADERS.index("Deduction ($)") + 1).value

    expected = round(report.total_deduction, 2)
    assert summary_total == expected
    assert trips_total == expected


def test_report_xlsx_has_summary_and_trips_sheets():
    # started_at is 15:00 UTC == 08:00 local (TZ), so this trip's local month
    # is June regardless of any UTC/local boundary subtlety -- not the case
    # under test here, just keeping the fixture unsurprising.
    trips = [_trip(category="business", distance_m=1609.344)]
    report = build_annual_report(trips, RATES, TZ, 2026)
    raw = to_report_xlsx(report, trips, RATES, TZ)
    wb = load_workbook(io.BytesIO(raw))

    assert wb.sheetnames == ["Summary", "Trips"]

    trips_ws = wb["Trips"]
    assert [c.value for c in trips_ws[1]] == list(HEADERS)
    assert trips_ws.cell(2, HEADERS.index("Purpose") + 1).value == "Meet client"

    summary_ws = wb["Summary"]
    assert summary_ws["A1"].value == "Annual Mileage Report: 2026"
    assert summary_ws["A3"].value == "Business miles"
    assert summary_ws["B3"].value == 1.0
    assert summary_ws["A8"].value == "Total deduction"
    assert summary_ws["B8"].value == 0.72  # 1mi @ $0.725/mi, float-rounded
    assert summary_ws["B8"].number_format == '"$"#,##0.00'
    assert summary_ws["A11"].value == "Month"  # month table header
    assert summary_ws["A12"].value == "Jun"


def test_report_xlsx_trips_sheet_carries_endpoint_label_and_dash_fallback():
    trips = [
        _trip(
            category="business", distance_m=1609.344,
            start_place_name="Grandma's house", end_place_name="Trailhead parking",
        ),
        _trip(
            category="business", distance_m=1609.344,
            start_place_name=None, start_lat=None, start_lon=None,
            end_place_name=None, end_lat=None, end_lon=None,
        ),
    ]
    report = build_annual_report(trips, RATES, TZ, 2026)
    raw = to_report_xlsx(report, trips, RATES, TZ)
    wb = load_workbook(io.BytesIO(raw))
    trips_ws = wb["Trips"]
    start_idx = HEADERS.index("Start location") + 1
    end_idx = HEADERS.index("End location") + 1
    assert trips_ws.cell(2, start_idx).value == "Grandma's house"
    assert trips_ws.cell(2, end_idx).value == "Trailhead parking"
    assert trips_ws.cell(3, start_idx).value == "--"
    assert trips_ws.cell(3, end_idx).value == "--"


def test_report_xlsx_shows_caveats_when_present():
    trips = [_trip(category="business", distance_m=1609.344, has_gap=True)]
    report = build_annual_report(trips, RATES, TZ, 2026)
    raw = to_report_xlsx(report, trips, RATES, TZ)
    wb = load_workbook(io.BytesIO(raw))
    summary_text = " ".join(
        str(c.value) for row in wb["Summary"].iter_rows() for c in row if c.value
    )
    assert "recording gap" in summary_text


def test_report_xlsx_warns_about_business_trip_without_purpose():
    trips = [_trip(category="business", purpose="")]
    report = build_annual_report(trips, RATES, TZ, 2026)
    raw = to_report_xlsx(report, trips, RATES, TZ)
    wb = load_workbook(io.BytesIO(raw))
    summary_text = " ".join(
        str(c.value) for row in wb["Summary"].iter_rows() for c in row if c.value
    )
    assert "1 business trip(s) have no purpose recorded" in summary_text


def test_report_xlsx_summary_has_by_vehicle_block():
    trips = [
        _trip(category="business", distance_m=1609.344, vehicle_name="Truck"),
        _trip(category="business", distance_m=1609.344 * 2, vehicle_name="Sedan"),
    ]
    report = build_annual_report(trips, RATES, TZ, 2026)
    raw = to_report_xlsx(report, trips, RATES, TZ)
    wb = load_workbook(io.BytesIO(raw))
    summary_rows = [
        [c.value for c in row] for row in wb["Summary"].iter_rows()
    ]
    flat = [str(v) for row in summary_rows for v in row if v is not None]
    assert "By vehicle" in flat
    assert "Truck" in flat
    assert "Sedan" in flat


def test_report_xlsx_no_caveats_block_when_clean():
    trips = [_trip(category="business", distance_m=1609.344)]
    report = build_annual_report(trips, RATES, TZ, 2026)
    raw = to_report_xlsx(report, trips, RATES, TZ)
    wb = load_workbook(io.BytesIO(raw))
    summary_text = " ".join(
        str(c.value) for row in wb["Summary"].iter_rows() for c in row if c.value
    )
    assert "Caveats" not in summary_text


def test_report_xlsx_summary_has_odometer_coverage_block_when_present():
    trips = [_trip(category="business", distance_m=1609.344)]
    report = build_annual_report(trips, RATES, TZ, 2026)
    coverage = [
        VehicleCoverage(
            vehicle_name="Truck",
            span_start=datetime(2026, 3, 1, tzinfo=TZ),
            span_end=datetime(2026, 9, 1, tzinfo=TZ),
            coverage=0.8,
            gap_m=20 * 1609.344,
            fully_bracketed=False,
        )
    ]
    raw = to_report_xlsx(report, trips, RATES, TZ, coverage)
    wb = load_workbook(io.BytesIO(raw))
    summary_text = " ".join(
        str(c.value) for row in wb["Summary"].iter_rows() for c in row if c.value
    )
    assert "Odometer reconciliation" in summary_text
    assert "Truck" in summary_text
    assert "80.0%" in summary_text


def test_report_xlsx_omits_odometer_coverage_block_when_none():
    trips = [_trip(category="business", distance_m=1609.344)]
    report = build_annual_report(trips, RATES, TZ, 2026)
    raw = to_report_xlsx(report, trips, RATES, TZ)
    wb = load_workbook(io.BytesIO(raw))
    summary_text = " ".join(
        str(c.value) for row in wb["Summary"].iter_rows() for c in row if c.value
    )
    assert "Odometer reconciliation" not in summary_text


def test_report_xlsx_has_matching_expense_comparison_and_ledger_sheet():
    from datetime import date
    from decimal import Decimal

    trips = [_trip(category="business", distance_m=1609.344, vehicle_id=7, vehicle_name="Truck")]
    expense_rows = [{
        "vehicle_id": 7,
        "vehicle_name": "Truck",
        "incurred_on": date(2026, 6, 1),
        "category": "fuel",
        "amount": Decimal("100.00"),
        "treatment": "business_use_allocated",
        "notes": "receipt 1",
    }]
    report = build_annual_report(trips, RATES, TZ, 2026)
    expense_report = build_expense_report(2026, trips, expense_rows, [], RATES, TZ)
    raw = to_report_xlsx(report, trips, RATES, TZ, None, expense_report, expense_rows)
    wb = load_workbook(io.BytesIO(raw))
    assert wb.sheetnames == ["Summary", "Trips", "Expenses"]
    summary_text = " ".join(
        str(c.value) for row in wb["Summary"].iter_rows() for c in row if c.value
    )
    assert "Standard vs. actual expense estimate" in summary_text
    assert "Provisional" in summary_text
    assert "missed driving" in summary_text
    assert [cell.value for cell in wb["Expenses"][1]] == [
        "Date", "Vehicle", "Category", "Amount ($)", "Tax treatment", "Notes",
    ]
    assert wb["Expenses"]["D2"].value == 100
    assert wb["Expenses"]["F2"].value == "receipt 1"


def test_report_xlsx_marks_inconsistent_odometer_span_ignored():
    from datetime import date
    from decimal import Decimal

    trips = [
        _trip(
            category="business", distance_m=1609.344 * 80,
            vehicle_id=7, vehicle_name="Truck",
        ),
        _trip(
            category="personal", distance_m=1609.344 * 20,
            vehicle_id=7, vehicle_name="Truck",
        ),
    ]
    expenses = [{
        "vehicle_id": 7, "vehicle_name": "Truck", "incurred_on": date(2026, 6, 1),
        "category": "fuel", "amount": Decimal("1000.00"),
        "treatment": "business_use_allocated", "notes": None,
    }]
    readings = [
        {
            "vehicle_id": 7, "vehicle_name": "Truck",
            "recorded_at": datetime(2026, 1, 1, tzinfo=TZ),
            "odometer_m": 1000 * 1609.344,
        },
        {
            "vehicle_id": 7, "vehicle_name": "Truck",
            "recorded_at": datetime(2027, 1, 1, tzinfo=TZ),
            "odometer_m": 1050 * 1609.344,
        },
    ]
    report = build_annual_report(trips, RATES, TZ, 2026)
    expense_report = build_expense_report(2026, trips, expenses, readings, RATES, TZ)
    raw = to_report_xlsx(report, trips, RATES, TZ, None, expense_report, expenses)
    wb = load_workbook(io.BytesIO(raw))
    summary_text = " ".join(
        str(cell.value) for row in wb["Summary"].iter_rows() for cell in row if cell.value
    )
    assert "Provisional (odometer ignored)" in summary_text
    assert "smaller than recorded business miles" in summary_text
    rows = list(wb["Summary"].iter_rows())
    headline = next(row for row in rows if row[0].value == "Business share")[1]
    header = next(i for i, row in enumerate(rows) if row[0].value == "Vehicle")
    business_use = rows[header + 1][3]
    for cell in (headline, business_use):
        assert (cell.value, cell.data_type, cell.number_format) == (0.8, "n", "0.0%")


def test_range_report_xlsx_titles_summary_with_range_label():
    from datetime import date

    trips = [_trip(category="business", distance_m=1609.344)]
    report = build_range_report(trips, RATES, TZ, date(2026, 4, 1), date(2026, 6, 30))
    raw = to_range_report_xlsx(report, trips, RATES, TZ)
    wb = load_workbook(io.BytesIO(raw))

    assert wb.sheetnames == ["Summary", "Trips"]
    summary_ws = wb["Summary"]
    assert summary_ws["A1"].value == "Mileage Report: 2026 Q2"
    assert summary_ws["A3"].value == "Business miles"
    assert summary_ws["B3"].value == 1.0


def test_range_report_xlsx_trips_sheet_filters_out_of_range_trips():
    from datetime import date

    in_range = _trip(category="business", distance_m=1609.344, purpose="In range")
    out_of_range = _trip(
        category="business", distance_m=1609.344, purpose="Out of range",
        started_at=datetime(2026, 9, 15, 15, 0, tzinfo=timezone.utc),  # Sep local
        ended_at=datetime(2026, 9, 15, 15, 30, tzinfo=timezone.utc),
    )
    trips = [in_range, out_of_range]
    report = build_range_report(trips, RATES, TZ, date(2026, 4, 1), date(2026, 6, 30))
    raw = to_range_report_xlsx(report, trips, RATES, TZ)
    wb = load_workbook(io.BytesIO(raw))

    trips_ws = wb["Trips"]
    purposes = [
        trips_ws.cell(row, HEADERS.index("Purpose") + 1).value
        for row in range(2, trips_ws.max_row + 1)
    ]
    assert "In range" in purposes
    assert "Out of range" not in purposes


def test_range_report_xlsx_trips_sheet_carries_endpoint_label_and_dash_fallback():
    from datetime import date

    trips = [
        _trip(
            category="business", distance_m=1609.344,
            start_place_name="Grandma's house", end_place_name="Trailhead parking",
        ),
        _trip(
            category="business", distance_m=1609.344,
            start_place_name=None, start_lat=None, start_lon=None,
            end_place_name=None, end_lat=None, end_lon=None,
        ),
    ]
    report = build_range_report(trips, RATES, TZ, date(2026, 4, 1), date(2026, 6, 30))
    raw = to_range_report_xlsx(report, trips, RATES, TZ)
    wb = load_workbook(io.BytesIO(raw))
    trips_ws = wb["Trips"]
    start_idx = HEADERS.index("Start location") + 1
    end_idx = HEADERS.index("End location") + 1
    assert trips_ws.cell(2, start_idx).value == "Grandma's house"
    assert trips_ws.cell(2, end_idx).value == "Trailhead parking"
    assert trips_ws.cell(3, start_idx).value == "--"
    assert trips_ws.cell(3, end_idx).value == "--"


def test_range_report_xlsx_no_odometer_or_expense_sections():
    from datetime import date

    trips = [_trip(category="business", distance_m=1609.344, has_gap=True)]
    report = build_range_report(trips, RATES, TZ, date(2026, 4, 1), date(2026, 6, 30))
    raw = to_range_report_xlsx(report, trips, RATES, TZ)
    wb = load_workbook(io.BytesIO(raw))
    summary_text = " ".join(
        str(c.value) for row in wb["Summary"].iter_rows() for c in row if c.value
    )
    assert "Odometer reconciliation" not in summary_text
    assert "Standard vs. actual" not in summary_text
    # Caveats (mileage-relevant ones) still render -- only the annual-only
    # sections are scoped out.
    assert "recording gap" in summary_text


def test_expenses_sheet_total_accumulates_large_values_with_decimal_precision():
    from datetime import date
    from decimal import Decimal

    amount = Decimal("9999999999.99")
    expenses = [{
        "vehicle_id": 7,
        "vehicle_name": "Truck",
        "incurred_on": date(2026, 1, 1),
        "category": "fuel",
        "amount": amount,
        "treatment": "business_use_allocated",
        "notes": None,
    } for _ in range(249)]
    expense_report = build_expense_report(2026, [], expenses, [], RATES, TZ)
    report = build_annual_report([], RATES, TZ, 2026)
    raw = to_report_xlsx(report, [], RATES, TZ, None, expense_report, expenses)
    ws = load_workbook(io.BytesIO(raw))["Expenses"]
    assert Decimal(str(ws.cell(ws.max_row, 4).value)) == Decimal("2489999999997.51")


def test_xlsx_streaming_preserves_styles_and_empty_totals():
    trips = [
        _trip(category="business", distance_m=1609.344),
        _trip(category="personal", exclusion="not_my_vehicle", distance_m=3218.688),
    ]
    ws = load_workbook(io.BytesIO(to_xlsx(trips, RATES, TZ)))["Trips"]

    assert ws.max_row == 4
    assert ws["A1"].font.bold
    assert ws["P2"].number_format == '"$"#,##0.00'
    assert ws["P3"].number_format == "General"
    assert ws["A4"].value == "Total"
    assert ws["A4"].font.bold
    assert ws["G4"].value == 1.0
    assert ws["P4"].value == round(0.725, 2)
    assert ws["P4"].number_format == '"$"#,##0.00'

    empty_ws = load_workbook(io.BytesIO(to_xlsx([], RATES, TZ)))["Trips"]
    assert empty_ws.max_row == 2
    assert [cell.value for cell in empty_ws[1]] == list(HEADERS)
    assert empty_ws["A2"].value == "Total"
    assert empty_ws["G2"].value == 0
    assert empty_ws["P2"].value == 0
    assert empty_ws["A2"].font.bold


def test_report_and_range_write_only_sheets_preserve_styles_and_widths():
    from datetime import date

    trips = [_trip(category="business", vehicle_name="Truck")]
    report = build_annual_report(trips, RATES, TZ, 2026)
    annual = load_workbook(io.BytesIO(to_report_xlsx(report, trips, RATES, TZ)))
    summary = annual["Summary"]
    assert annual.sheetnames == ["Summary", "Trips"]
    assert summary["A1"].font.bold and summary["A1"].font.sz == 14
    assert summary["A11"].value == "Month" and summary["A11"].font.bold
    assert summary.column_dimensions["A"].width == 32
    assert summary.column_dimensions["K"].width == 18
    assert annual["Trips"]["A1"].font.bold

    range_report = build_range_report(trips, RATES, TZ, date(2026, 4, 1), date(2026, 6, 30))
    ranged = load_workbook(io.BytesIO(to_range_report_xlsx(range_report, trips, RATES, TZ)))
    assert ranged["Summary"]["A1"].value == "Mileage Report: 2026 Q2"
    assert ranged["Summary"]["A1"].font.bold
    assert ranged["Summary"].column_dimensions["A"].width == 32
    assert ranged["Trips"].max_row == 3


def test_expenses_write_only_sheet_preserves_date_currency_styles_and_widths():
    from datetime import date
    from decimal import Decimal

    expenses = [{
        "vehicle_id": 7,
        "vehicle_name": "Truck",
        "incurred_on": date(2026, 6, 1),
        "category": "fuel",
        "amount": Decimal("12.34"),
        "treatment": "business_use_allocated",
        "notes": "receipt",
    }]
    report = build_annual_report([], RATES, TZ, 2026)
    expense_report = build_expense_report(2026, [], expenses, [], RATES, TZ)
    wb = load_workbook(io.BytesIO(to_report_xlsx(
        report, [], RATES, TZ, None, expense_report, expenses,
    )))
    ws = wb["Expenses"]

    assert [cell.value for cell in ws[1]] == [
        "Date", "Vehicle", "Category", "Amount ($)", "Tax treatment", "Notes",
    ]
    assert ws["A1"].font.bold
    assert ws["A2"].value.date() == date(2026, 6, 1)
    assert ws["D2"].number_format == '"$"#,##0.00'
    assert ws["A3"].value == "Total" and ws["A3"].font.bold
    assert ws["D3"].number_format == '"$"#,##0.00'
    assert [ws.column_dimensions[col].width for col in "ABCDEF"] == [14, 22, 24, 14, 24, 36]


@pytest.mark.parametrize("failure", ["row-validation", "save"])
def test_xlsx_writer_failure_cleans_only_its_own_temporary_file(monkeypatch, failure):
    original_workbook = openpyxl.Workbook
    unrelated_wb = original_workbook(write_only=True)
    unrelated_ws = unrelated_wb.create_sheet("Unrelated")
    unrelated_ws.append(["still owned by another workbook"])
    unrelated_path = unrelated_ws._writer.out
    assert os.path.exists(unrelated_path)

    workbooks = []

    def workbook_factory(*args, **kwargs):
        wb = original_workbook(*args, **kwargs)
        workbooks.append(wb)
        if failure == "save":
            def fail_save(_buffer):
                raise RuntimeError("injected XLSX save failure")

            wb.save = fail_save
        return wb

    monkeypatch.setattr(openpyxl, "Workbook", workbook_factory)
    trips = [_trip(notes="bad\x01text")] if failure == "row-validation" else [_trip()]
    error_type = IllegalCharacterError if failure == "row-validation" else RuntimeError

    try:
        with pytest.raises(error_type):
            to_xlsx(trips, RATES, TZ)

        owned_writer = workbooks[0]["Trips"]._writer
        assert not os.path.exists(owned_writer.out)
        assert getattr(owned_writer.xf, "gi_frame", None) is None
        assert os.path.exists(unrelated_path)
    finally:
        unrelated_ws.close()
        unrelated_writer = unrelated_ws._writer
        unrelated_writer.close()
        unrelated_writer.cleanup()
        unrelated_wb.close()


@pytest.mark.parametrize("with_trips", [True, False])
def test_report_xlsx_summary_carries_the_carried_rate_line(with_trips):
    trips = [_trip(started_at=datetime(2027, 6, 15, 15, 0, tzinfo=timezone.utc),
                   ended_at=datetime(2027, 6, 15, 15, 30, tzinfo=timezone.utc))] if with_trips else []
    annual = build_annual_report(trips, RATES, TZ, 2027)
    ranged = build_range_report(trips, RATES, TZ, date(2027, 1, 1), date(2027, 12, 31))
    for raw in (to_report_xlsx(annual, trips, RATES, TZ), to_range_report_xlsx(ranged, trips, RATES, TZ)):
        rows = [[c.value for c in row] for row in load_workbook(io.BytesIO(raw))["Summary"].iter_rows()]
        flat = [v for row in rows for v in row if v is not None]
        assert "Caveats: review before filing" in flat
        assert (
            "No 2027 mileage rate is saved. 2027 figures use the 2026 rate of "
            "$0.7250/mi until you add one."
        ) in flat


def test_trip_export_rows_for_a_carried_year_keep_their_shape():
    own = build_export_rows([_trip()], RATES, TZ)
    carried = build_export_rows(
        [_trip(started_at=datetime(2027, 6, 15, 15, 0, tzinfo=timezone.utc),
               ended_at=datetime(2027, 6, 15, 15, 30, tzinfo=timezone.utc))],
        RATES, TZ,
    )
    assert len(carried) == len(own) == 1
    assert len(carried[0]) == len(own[0]) == len(HEADERS)
    deduction = HEADERS.index("Deduction ($)")
    assert carried[0][deduction] == own[0][deduction]
    assert [value for i, value in enumerate(carried[0]) if i != HEADERS.index("Date")] == [
        value for i, value in enumerate(own[0]) if i != HEADERS.index("Date")
    ]
