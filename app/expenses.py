"""Pure actual-expense comparison arithmetic.

Tax-method eligibility and depreciation schedules depend on facts this app
does not possess. This module therefore compares only the entered annual
figures and keeps every uncertainty explicit; it never recommends or selects
a filing method.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from zoneinfo import ZoneInfo

from app.rates import YearRate, deduction

CENT = Decimal("0.01")
# The nearer of two readings around a boundary must be this close to it.
ANCHOR_WINDOW = timedelta(days=31)
STANDARD_EXTRA_CATEGORIES = ("parking", "tolls")

EXPENSE_CATEGORIES = (
    "fuel", "maintenance_repairs", "tires", "insurance",
    "registration_taxes", "lease_payments", "depreciation",
    "parking", "tolls", "other",
)
EXPENSE_TREATMENTS = ("business_use_allocated", "fully_business")
CATEGORY_LABELS = {
    "fuel": "Fuel",
    "maintenance_repairs": "Maintenance / repairs",
    "tires": "Tires",
    "insurance": "Insurance",
    "registration_taxes": "Registration / taxes",
    "lease_payments": "Lease payments",
    "depreciation": "Depreciation",
    "parking": "Parking",
    "tolls": "Tolls",
    "other": "Other",
}
TREATMENT_LABELS = {
    "business_use_allocated": "Business-use allocated",
    "fully_business": "Fully business",
}

EXPENSE_CONFLICT_LABELS = {
    "vehicle": "The expense vehicle does not match the linked trip vehicle.",
    "date": "The expense date does not match the linked trip's local date.",
    "not_my_vehicle": (
        "The linked trip is excluded as not one of my vehicles, so it contributes "
        "to no vehicle total."
    ),
}


@dataclass(frozen=True)
class ExpenseAttribution:
    """One linked ledger row, kept separate from method arithmetic."""

    trip_id: int
    expense_id: int | None
    amount: Decimal
    conflicts: tuple[str, ...] = ()


def expense_conflicts(expense: dict, tz: ZoneInfo) -> tuple[str, ...]:
    """Return stable conflict codes for a linked expense.

    The expense remains authoritative for its vehicle, date, and amount. These
    checks only describe disagreements with the linked trip so callers can
    render the same warning on each expense surface without mutating either
    record.
    """
    if expense.get("trip_id") is None:
        return ()
    conflicts: list[str] = []
    trip_vehicle_id = expense.get("trip_vehicle_id")
    if "trip_vehicle_id" in expense and trip_vehicle_id != expense.get("vehicle_id"):
        conflicts.append("vehicle")
    trip_started_at = expense.get("trip_started_at")
    if trip_started_at is not None:
        trip_local_date = (
            trip_started_at.astimezone(tz).date()
            if trip_started_at.tzinfo is not None
            else trip_started_at.date()
        )
        if expense.get("incurred_on") != trip_local_date:
            conflicts.append("date")
    if expense.get("trip_exclusion") == "not_my_vehicle":
        conflicts.append("not_my_vehicle")
    return tuple(conflicts)


@dataclass(frozen=True)
class ExpenseComparison:
    vehicle_id: int
    vehicle_name: str
    business_m: float
    denominator_m: float
    denominator_source: str
    provisional: bool
    invalid_odometer: bool
    business_pct: Decimal | None
    allocated_expenses: Decimal
    fully_business_expenses: Decimal
    standard_total: Decimal | None
    actual_total: Decimal | None
    difference: Decimal | None
    larger_estimate: str | None
    # Fully-business parking and tolls, which the standard method adds.
    standard_extras: Decimal = Decimal("0.00")
    # An Odometer-backed share whose span was estimated or anchored at a
    # first or last reading inside the year.
    interpolated: bool = False
    # Shown on the annual report page only.
    provisional_reason: str | None = None


@dataclass(frozen=True)
class ExpenseReport:
    comparisons: list[ExpenseComparison] = field(default_factory=list)
    category_totals: dict[str, Decimal] = field(default_factory=dict)
    allocated_total: Decimal = Decimal("0.00")
    fully_business_total: Decimal = Decimal("0.00")
    ledger_total: Decimal = Decimal("0.00")
    trip_expenses: dict[int, Decimal] = field(default_factory=dict)
    attributions: list[ExpenseAttribution] = field(default_factory=list)


def default_treatment(category: str) -> str:
    return "fully_business" if category in ("parking", "tolls") else "business_use_allocated"


def _money(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def _decimal(value) -> Decimal:
    return value if isinstance(value, Decimal) else Decimal(str(value))


def comparison_status(line: ExpenseComparison) -> str:
    if line.business_pct is None:
        return "Unavailable"
    if line.invalid_odometer:
        return "Provisional (odometer ignored)"
    if line.provisional:
        return "Provisional"
    return "Odometer-backed"


def comparison_caveat_lines(lines: list[ExpenseComparison]) -> list[str]:
    """Shared HTML/XLSX wording so uncertainty cannot drift by format."""
    caveats = [
        "Odograph compares entered amounts only; it does not determine method eligibility, depreciation, basis adjustments, or recapture.",
        "The larger estimate is informational, not a filing recommendation; method choices can have multi-year consequences.",
    ]
    if any(line.provisional for line in lines):
        caveats.append(
            "Provisional comparisons use GPS-detected total miles; missed driving can make the business-use percentage and actual-method estimate too high."
        )
    if any(line.interpolated for line in lines):
        caveats.append(
            "An Odometer-backed share estimates the reading at January 1 from the readings around it, or starts or ends at a vehicle's first or last reading when it was not driven before or after."
        )
    other_fully = sum(
        (line.fully_business_expenses - line.standard_extras for line in lines),
        Decimal("0"),
    )
    if other_fully > 0:
        caveats.append(
            f"Fully-business expenses other than parking and tolls (${other_fully:,.2f}) count toward the actual-method total only; the standard mileage rate already covers them."
        )
    if any(line.invalid_odometer for line in lines):
        caveats.append(
            "An inconsistent full-year odometer span (one or more readings did not increase, or the span was smaller than recorded business miles) was ignored and the comparison fell back to GPS-detected miles."
        )
    if any(line.business_pct is None for line in lines):
        caveats.append(
            "A comparison is unavailable when total vehicle miles are zero; fully-business expenses remain listed separately."
        )
    return caveats


def _microseconds(value: timedelta) -> int:
    return value // timedelta(microseconds=1)


def _utc(value: datetime) -> datetime:
    # Same-tzinfo subtraction is wall-clock arithmetic; elapsed time is not.
    return value.astimezone(timezone.utc)


def _interpolate(boundary: datetime, before: dict, after: dict) -> Decimal | None:
    boundary, start, end = _utc(boundary), _utc(before["recorded_at"]), _utc(after["recorded_at"])
    if min(boundary - start, end - boundary) > ANCHOR_WINDOW:
        return None
    low, high = _decimal(before["odometer_m"]), _decimal(after["odometer_m"])
    fraction = Decimal(_microseconds(boundary - start)) / Decimal(_microseconds(end - start))
    return low + (high - low) * fraction


@dataclass(frozen=True)
class OdometerSpan:
    start_m: Decimal
    end_m: Decimal
    # Readings bounding the rollback check, inclusive.
    first_used: dict
    last_used: dict
    interpolated: bool


def odometer_span(
    year_start: datetime,
    next_year_start: datetime,
    start_before: dict | None,
    start_after: dict | None,
    end_before: dict | None,
    end_after: dict | None,
    first_trip: datetime | None,
    last_trip: datetime | None,
) -> OdometerSpan | None:
    """Anchor a vehicle's odometer at both year boundaries, or return None.

    start_before is the last reading at or before the year start and
    start_after the first after it; end_before is the last reading before
    the next year start and end_after the first at or after it. first_trip
    and last_trip are the vehicle's earliest and latest counted trip starts
    in the year.
    """
    interpolated = False
    if start_before is not None and start_before["recorded_at"] == year_start:
        start_m, first_used = _decimal(start_before["odometer_m"]), start_before
    elif start_before is not None:
        if start_after is None:
            return None
        start_m = _interpolate(year_start, start_before, start_after)
        if start_m is None:
            return None
        first_used, interpolated = start_before, True
    elif (
        start_after is not None
        and start_after["recorded_at"] < next_year_start
        and (first_trip is None or first_trip >= start_after["recorded_at"])
    ):
        start_m, first_used, interpolated = _decimal(start_after["odometer_m"]), start_after, True
    else:
        return None

    if end_after is not None and end_after["recorded_at"] == next_year_start:
        end_m, last_used = _decimal(end_after["odometer_m"]), end_after
    elif end_after is not None:
        if end_before is None:
            return None
        end_m = _interpolate(next_year_start, end_before, end_after)
        if end_m is None:
            return None
        last_used, interpolated = end_after, True
    elif (
        end_before is not None
        and end_before["recorded_at"] >= year_start
        and (last_trip is None or last_trip <= end_before["recorded_at"])
    ):
        end_m, last_used, interpolated = _decimal(end_before["odometer_m"]), end_before, True
    else:
        return None
    if first_used is last_used:
        # One reading at both boundaries measures no span.
        return None
    return OdometerSpan(start_m, end_m, first_used, last_used, interpolated)


def _elapsed(first: datetime, second: datetime) -> timedelta:
    """Real time between two moments. Unlike converting both to UTC, this
    cannot overflow at the ends of the calendar."""
    wall = first.replace(tzinfo=None) - second.replace(tzinfo=None)
    none = timedelta(0)
    return abs(wall - ((first.utcoffset() or none) - (second.utcoffset() or none)))


def _missing_anchor_reason(
    boundary: datetime, before: dict | None, after: dict | None,
    stand_in: dict | None, trips_beyond: bool,
) -> str | None:
    """Why odometer_span has no value at a boundary, or None when it has one.

    Follows its rules from the reading times alone, never their values.
    stand_in is the only reading when it lies inside the year, and
    trips_beyond says trips on its far side keep it from being used.
    """
    rows = [row for row in (before, after) if row is not None]
    if not rows or any(row["recorded_at"] == boundary for row in rows):
        return None

    def away(row: dict) -> timedelta:
        return _elapsed(row["recorded_at"], boundary)

    nearest = min(rows, key=away)
    if len(rows) == 2:
        if away(nearest) <= ANCHOR_WINDOW:
            return None
        detail = ""
    elif stand_in is not None:
        if not trips_beyond:
            return None
        detail = f", with trips {'after' if after is None else 'before'} it"
    else:
        detail = f", with none {'after' if after is None else 'before'} that date"
    if not away(nearest):
        # Python never finds a time in another zone equal to one the clocks
        # repeat or skip, so the rule treats this as a reading beside the
        # boundary and needs one on the other side.
        return (
            f"No odometer value for January 1, {boundary.year}: the clocks changed around "
            f"midnight, so the reading at that time needs one {'after' if after is None else 'before'} it too."
        )
    side = "before" if nearest is before else "after"
    # Never rounded up or down: a reading minutes past the anchor window must
    # not read as inside it.
    days, rest = divmod(away(nearest), timedelta(days=1))
    if days == 0:
        distance = "less than a day"
    else:
        distance = f"{'more than ' if rest else ''}{days} {'day' if days == 1 else 'days'}"
    return (
        f"No odometer value for January 1, {boundary.year}: the nearest reading is "
        f"{distance} {side}{detail}."
    )


def _provisional_reason(
    span: OdometerSpan | None,
    rollback: bool,
    year_start: datetime,
    next_year_start: datetime,
    start_before: dict | None,
    start_after: dict | None,
    end_before: dict | None,
    end_after: dict | None,
    first_trip: datetime | None,
    last_trip: datetime | None,
) -> str | None:
    if span is not None:
        if rollback:
            return "An odometer reading is lower than the one before it."
        if span.start_m.is_nan() or span.end_m.is_nan():
            return "The odometer readings cannot be compared."
        if span.end_m <= span.start_m:
            return "The calculated odometer span shows no increase."
        return "The calculated odometer span is smaller than the recorded business miles."
    if start_before is None and start_after is None:
        return None
    first = last = None
    if start_before is None and start_after["recorded_at"] < next_year_start:
        first = start_after
    if end_after is None and end_before is not None and end_before["recorded_at"] >= year_start:
        last = end_before
    reasons = [
        _missing_anchor_reason(
            year_start, start_before, start_after, first,
            first is not None and first_trip is not None and first_trip < first["recorded_at"],
        ),
        _missing_anchor_reason(
            next_year_start, end_before, end_after, last,
            last is not None and last_trip is not None and last_trip > last["recorded_at"],
        ),
    ]
    return (
        " ".join(reason for reason in reasons if reason)
        or "One odometer reading serves both ends of the year, so it measures no distance."
    )


def provisional_reason(span: OdometerSpan | None, rollback: bool, *span_inputs) -> str | None:
    """Say why a Provisional comparison did not use the vehicle's readings.

    span_inputs are odometer_span's arguments and span is what it returned for
    them; a span given here is one the caller refused. None when the vehicle
    has no readings. An explanation must never fail the report it explains, so
    any error gives None too.
    """
    try:
        return _provisional_reason(span, rollback, *span_inputs)
    except Exception:
        return None


def build_expense_report(
    year: int,
    trips: list[dict],
    expenses: list[dict],
    odometer_readings: list[dict],
    rates: dict[int, YearRate],
    tz: ZoneInfo,
) -> ExpenseReport:
    """Build per-vehicle method estimates using stable vehicle IDs.

    The caller may pass a coarse DB-side year window. Local-year checks stay
    here because report attribution, rate selection, and the odometer boundary
    must all agree at UTC/local-midnight edges.
    """
    year_start = datetime(year, 1, 1, tzinfo=tz)
    next_year_start = datetime(year + 1, 1, 1, tzinfo=tz)

    names: dict[int, str] = {}
    business_m: dict[int, float] = {}
    gps_total_m: dict[int, float] = {}
    business_by_month: dict[int, dict[int, float]] = {}
    trip_span: dict[int, tuple[datetime, datetime]] = {}
    trips_by_id = {
        trip["id"]: trip for trip in trips if trip.get("id") is not None
    }
    for trip in trips:
        vehicle_id = trip.get("vehicle_id")
        if vehicle_id is None:
            continue
        local_start = trip["started_at"].astimezone(tz)
        if local_start.year != year:
            continue
        # not_my_vehicle: no vehicle of the maintainer's was involved, so the
        # trip reaches neither the odometer-vs-GPS denominator nor anything
        # derived from it. not_deductible: the car did the miles, so it still
        # counts toward gps_total_m, but never toward business_m or the
        # month-by-month standard-mileage base below, even when its own
        # category is "business".
        exclusion = trip.get("exclusion")
        if exclusion == "not_my_vehicle":
            continue
        names[vehicle_id] = trip.get("vehicle_name") or f"Vehicle {vehicle_id}"
        started_at = trip["started_at"]
        first, last = trip_span.get(vehicle_id, (started_at, started_at))
        trip_span[vehicle_id] = (min(first, started_at), max(last, started_at))
        distance_m = float(trip["display_distance_m"])
        gps_total_m[vehicle_id] = gps_total_m.get(vehicle_id, 0.0) + distance_m
        if exclusion != "not_deductible" and trip["category"] == "business":
            business_m[vehicle_id] = business_m.get(vehicle_id, 0.0) + distance_m
            months = business_by_month.setdefault(vehicle_id, {})
            months[local_start.month] = months.get(local_start.month, 0.0) + distance_m

    category_totals: dict[str, Decimal] = {}
    allocated_by_vehicle: dict[int, Decimal] = {}
    fully_by_vehicle: dict[int, Decimal] = {}
    extras_by_vehicle: dict[int, Decimal] = {}
    trip_expenses: dict[int, Decimal] = {}
    attributions: list[ExpenseAttribution] = []
    for expense in expenses:
        if expense["incurred_on"].year != year:
            continue
        vehicle_id = expense["vehicle_id"]
        names[vehicle_id] = expense.get("vehicle_name") or f"Vehicle {vehicle_id}"
        amount = _decimal(expense["amount"])
        category = expense["category"]
        category_totals[category] = category_totals.get(category, Decimal("0")) + amount
        target = fully_by_vehicle if expense["treatment"] == "fully_business" else allocated_by_vehicle
        target[vehicle_id] = target.get(vehicle_id, Decimal("0")) + amount
        if expense["treatment"] == "fully_business" and category in STANDARD_EXTRA_CATEGORIES:
            extras_by_vehicle[vehicle_id] = extras_by_vehicle.get(vehicle_id, Decimal("0")) + amount
        trip_id = expense.get("trip_id")
        if trip_id is not None:
            trip_expenses[trip_id] = trip_expenses.get(trip_id, Decimal("0")) + amount
            linked_trip = trips_by_id.get(trip_id)
            conflict_row = expense
            if linked_trip is not None:
                conflict_row = {
                    **expense,
                    "trip_vehicle_id": linked_trip.get("vehicle_id"),
                    "trip_started_at": linked_trip.get("started_at"),
                    "trip_exclusion": linked_trip.get("exclusion"),
                }
            attributions.append(ExpenseAttribution(
                trip_id=trip_id,
                expense_id=expense.get("id"),
                amount=_money(amount),
                conflicts=expense_conflicts(conflict_row, tz),
            ))

    readings_by_vehicle: dict[int, list[dict]] = {}
    for reading in odometer_readings:
        vehicle_id = reading["vehicle_id"]
        names[vehicle_id] = reading.get("vehicle_name") or names.get(vehicle_id, f"Vehicle {vehicle_id}")
        readings_by_vehicle.setdefault(vehicle_id, []).append(reading)

    comparisons = []
    vehicle_ids = set(gps_total_m) | set(allocated_by_vehicle) | set(fully_by_vehicle)
    for vehicle_id in vehicle_ids:
        biz_m = business_m.get(vehicle_id, 0.0)
        readings = sorted(
            readings_by_vehicle.get(vehicle_id, []),
            key=lambda row: (row["recorded_at"], row.get("id") or 0),
        )
        start_before = start_after = end_before = end_after = None
        for row in readings:
            stamp = row["recorded_at"]
            if stamp <= year_start:
                start_before = row
            elif start_after is None:
                start_after = row
            if stamp < next_year_start:
                end_before = row
            elif end_after is None:
                end_after = row
        first_trip, last_trip = trip_span.get(vehicle_id, (None, None))
        span_inputs = (
            year_start, next_year_start, start_before, start_after,
            end_before, end_after, first_trip, last_trip,
        )
        span = odometer_span(*span_inputs)
        has_rollback = False
        invalid_odometer = False
        interpolated = False
        denominator_source = "gps"
        denominator_m = gps_total_m.get(vehicle_id, 0.0)
        denominator_decimal = _decimal(denominator_m)
        provisional = True
        if span is not None:
            first_index = next(i for i, row in enumerate(readings) if row is span.first_used)
            last_index = next(i for i, row in enumerate(readings) if row is span.last_used)
            used = readings[first_index:last_index + 1]
            has_rollback = any(
                _decimal(current["odometer_m"]) < _decimal(previous["odometer_m"])
                for previous, current in zip(used, used[1:])
            )
            delta = span.end_m - span.start_m
            # A positive delta can still be impossible: business mileage is a
            # subset of total mileage, so it cannot exceed the odometer span.
            # An endpoint-only check also hides an internal rollback, which
            # makes the overall delta untrustworthy even when it stays positive.
            # Falling back preserves the approved all-category GPS denominator.
            if not has_rollback and delta >= _decimal(biz_m) and delta > 0:
                denominator_decimal = delta
                denominator_m = float(delta)
                denominator_source = "odometer"
                provisional = False
                interpolated = span.interpolated
            else:
                invalid_odometer = True

        pct = _decimal(biz_m) / denominator_decimal if denominator_decimal > 0 else None
        reason = None
        if provisional and pct is not None:
            reason = provisional_reason(span, has_rollback, *span_inputs)
        allocated = _money(allocated_by_vehicle.get(vehicle_id, Decimal("0")))
        fully = _money(fully_by_vehicle.get(vehicle_id, Decimal("0")))
        extras = _money(extras_by_vehicle.get(vehicle_id, Decimal("0")))
        standard_base = Decimal("0")
        any_rate = False
        for month, meters in business_by_month.get(vehicle_id, {}).items():
            value = deduction(meters, year, rates, month)
            if value is not None:
                standard_base += _decimal(value)
                any_rate = True
        standard_total = _money(standard_base + extras) if any_rate or biz_m == 0 else None
        actual_total = _money(allocated * pct + fully) if pct is not None else None
        difference = None
        leader = None
        if standard_total is not None and actual_total is not None:
            difference = _money(abs(actual_total - standard_total))
            if actual_total > standard_total:
                leader = "actual"
            elif standard_total > actual_total:
                leader = "standard"
            else:
                leader = "tie"
        comparisons.append(ExpenseComparison(
            vehicle_id=vehicle_id,
            vehicle_name=names[vehicle_id],
            business_m=biz_m,
            denominator_m=denominator_m,
            denominator_source=denominator_source,
            provisional=provisional,
            invalid_odometer=invalid_odometer,
            business_pct=pct,
            allocated_expenses=allocated,
            fully_business_expenses=fully,
            standard_total=standard_total,
            actual_total=actual_total,
            difference=difference,
            larger_estimate=leader,
            standard_extras=extras,
            interpolated=interpolated,
            provisional_reason=reason,
        ))

    comparisons.sort(key=lambda line: (line.vehicle_name.casefold(), line.vehicle_id))
    normalized_categories = {key: _money(value) for key, value in category_totals.items()}
    allocated_total = _money(sum(allocated_by_vehicle.values(), Decimal("0")))
    fully_total = _money(sum(fully_by_vehicle.values(), Decimal("0")))
    return ExpenseReport(
        comparisons=comparisons,
        category_totals=normalized_categories,
        allocated_total=allocated_total,
        fully_business_total=fully_total,
        ledger_total=_money(allocated_total + fully_total),
        trip_expenses={trip_id: _money(amount) for trip_id, amount in trip_expenses.items()},
        attributions=attributions,
    )
