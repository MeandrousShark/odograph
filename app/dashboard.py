"""Weekly dashboard presentation model. Pure core (this module) + thin I/O
wrapper (the `GET /` route in app/ui/stats.py), same "pure function, thin
wrapper" split as `app/rates.py` and `app/missing_trip.py` -- the
week-normalization and bucketing rules are the part that must be exactly
right, so they live here where they're testable without a database.

Nothing in this module issues a query or knows about FastAPI/Jinja; it
consumes already-fetched `TRIP_COLUMNS` rows (app/trip_queries.py) and an
already-summed expense total, and returns a tree of frozen dataclasses for a
template to render.
"""
from __future__ import annotations

import calendar
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from app.api_common import MAX_YEAR, MIN_YEAR
from app.missing_trip import MissingTripBadge, missing_trip_badge
from app.rates import CarriedRate, YearRate, carried_rate, deduction
from app.trip_warnings import trip_warnings


@dataclass(frozen=True)
class WeekBounds:
    monday: date
    start: datetime
    end: datetime


@dataclass(frozen=True)
class DistanceBreakdown:
    """`unclassified_m` is never folded into `business_m` or `personal_m`:
    an unclassified trip has no known tax treatment yet, and silently
    counting its miles toward either bucket would misstate the very number
    the attention strip exists to flag as unresolved.
    """
    total_m: float
    business_m: float
    personal_m: float
    unclassified_m: float
    nondeductible_m: float = 0.0


@dataclass(frozen=True)
class DailyDistanceBreakdown:
    """Distance meters for one local calendar day of the dashboard week."""

    day: date
    business_m: float
    personal_m: float
    unclassified_m: float
    nondeductible_m: float

    @property
    def total_m(self) -> float:
        """Return the day's total across all four displayed states."""
        return (
            self.business_m + self.personal_m
            + self.unclassified_m + self.nondeductible_m
        )


@dataclass(frozen=True)
class DeductionEstimate:
    """`available=False` (and `amount=None`) means at least one local
    `(year, month)` bucket with nonzero business meters has no published
    rate for that period. A partial sum silently omitting that bucket would
    look like a real number while actually understating the deduction --
    worse than an honest "unavailable, add a rate" prompt, since a user has
    no way to tell a partial total from a complete one just by looking at it.
    """
    amount: float | None
    available: bool
    # The latest bucket year priced with an earlier year's rate, if any.
    carried: CarriedRate | None = None


@dataclass(frozen=True)
class DayGroup:
    day: date
    is_today: bool
    is_yesterday: bool
    trips: list[dict]


@dataclass(frozen=True)
class AttentionStrip:
    """Week-scoped attention items. The unclassified queue is account-wide,
    not part of this week model: the template shows it from the page's
    `review_count`, so it links to the whole Review queue.
    """
    missing_trip_count: int
    missing_trip_url: str | None


@dataclass(frozen=True)
class WeekNav:
    week_start: date
    week_end: date
    prev_week_start: date
    next_week_start: date
    is_current_week: bool

    @property
    def has_prev_week(self) -> bool:
        """Whether the previous week's Monday is in the years the app accepts."""
        return self.prev_week_start.year >= MIN_YEAR

    @property
    def has_next_week(self) -> bool:
        """Whether the next week's Monday is in the years the app accepts."""
        return self.next_week_start.year <= MAX_YEAR


@dataclass(frozen=True)
class WeekDashboard:
    trip_count: int
    distance: DistanceBreakdown
    daily_series: list[DailyDistanceBreakdown]
    expense_total: Decimal | float
    deduction: DeductionEstimate
    day_groups: list[DayGroup]
    attention: AttentionStrip | None  # None when the week has no missing-trip badges
    nav: WeekNav


def format_week_range(start: date, end: date) -> str:
    """Format a dashboard week as a friendly US date range."""
    return (
        f"{calendar.month_abbr[start.month]} {start.day}, {start.year} - "
        f"{calendar.month_abbr[end.month]} {end.day}, {end.year}"
    )


def parse_week_anchor(week_str: str, tz: ZoneInfo, now: datetime) -> date:
    """Parse the `week` query value as an anchor date, same forgiving posture
    as `parse_date_range` (app/ui/_common.py): a bookmarked or hand-edited
    `?week=` is never worth a 400, and there's no meaningful "invalid week"
    state for a dashboard to render, so absent/malformed/nonsense values
    all fall back to today, as does a date outside the years the API
    accepts (a week at either end of the calendar cannot compute its
    neighbors). The caller still normalizes whatever this returns
    (including a valid-but-arbitrary weekday) through `week_bounds`.
    """
    if week_str:
        try:
            anchor = date.fromisoformat(week_str)
        except ValueError:
            pass
        else:
            if MIN_YEAR <= anchor.year <= MAX_YEAR:
                return anchor
    return now.astimezone(tz).date()


def week_bounds(anchor_date: date, tz: ZoneInfo) -> WeekBounds:
    """Normalize `anchor_date` to its containing Monday-based local week and
    return that Monday plus half-open aware-datetime bounds
    (`start <= t < end`).

    `start`/`end` are built by attaching `tz` directly to local calendar-date
    components (`datetime(year, month, day, tzinfo=tz)`), the same
    convention `_month_bounds` (app/ui/_common.py) uses for month boundaries --
    never by adding a `timedelta` to an already-aware datetime, which would
    silently smear across a DST transition (e.g. "add 7 days" landing at
    23:00 or 01:00 instead of local midnight). Building from calendar dates
    instead means a week containing a spring-forward transition is honestly
    167 wall-clock hours, and one containing a fall-back transition is 169,
    rather than a boundary that's off by an hour without anyone noticing.
    """
    monday = anchor_date - timedelta(days=anchor_date.weekday())
    start = datetime(monday.year, monday.month, monday.day, tzinfo=tz)
    next_monday = monday + timedelta(days=7)
    end = datetime(next_monday.year, next_monday.month, next_monday.day, tzinfo=tz)
    return WeekBounds(monday=monday, start=start, end=end)


DISTANCE_STATES = ("business", "personal", "unclassified", "nondeductible")


def distance_state(trip: dict) -> str | None:
    """The series a trip's miles count in, or None for `not_my_vehicle`.

    `not_deductible` wins before the category, so another driver's business
    trip is never counted as business miles.
    """
    exclusion = trip.get("exclusion")
    if exclusion == "not_my_vehicle":
        return None
    if exclusion == "not_deductible":
        return "nondeductible"
    category = trip.get("category")
    if category in ("business", "personal"):
        return category
    return "unclassified"


def daily_distances(
    trips: Iterable[dict], tz: ZoneInfo, first_day: date, day_count: int,
) -> list[DailyDistanceBreakdown]:
    """One breakdown per local day from `first_day`, by each trip's local
    start date in `tz`. The dashboard's week chart and the month calendar
    both call this, so a calendar day always matches the week chart. Trips
    starting outside the days are ignored; only `started_at`,
    `display_distance_m`, `category` and `exclusion` are read.
    """
    buckets: dict[date, dict[str, float]] = {}
    for trip in trips:
        state = distance_state(trip)
        if state is None:
            continue
        day = trip["started_at"].astimezone(tz).date()
        meters = buckets.setdefault(day, dict.fromkeys(DISTANCE_STATES, 0.0))
        meters[state] += float(trip.get("display_distance_m") or 0.0)

    series = []
    for offset in range(day_count):
        day = first_day + timedelta(days=offset)
        meters = buckets.get(day, dict.fromkeys(DISTANCE_STATES, 0.0))
        series.append(DailyDistanceBreakdown(
            day=day,
            business_m=meters["business"],
            personal_m=meters["personal"],
            unclassified_m=meters["unclassified"],
            nondeductible_m=meters["nondeductible"],
        ))
    return series


def build_week_dashboard(
    trips: list[dict],
    expense_total: Decimal | float,
    rates: dict[int, YearRate],
    week_start: date,
    tz: ZoneInfo,
    now: datetime,
    missing_trip_threshold_m: float,
) -> WeekDashboard:
    """Build the full dashboard model from one week's already-fetched
    `TRIP_COLUMNS` rows and one already-summed expense total.

    Every summary figure below (trip count, distance breakdown, deduction
    buckets, missing-trip badges), `day_groups` and `daily_series` (through
    `daily_distances`, shared with the month calendar) is derived from the
    same fetched `trips` -- never a second aggregate query -- so the summary
    cards and the trip cards underneath them cannot drift apart.

    The unclassified-trip count shown in the attention strip is deliberately
    not derived here: it covers the account's whole Review queue, not just
    this week, so the template reads the page's `review_count` instead. The
    week's own unclassified distance stays in `distance.unclassified_m`.

    `week_start` is re-normalized through `week_bounds` rather than trusted
    as an already-correct Monday, so a caller passing an arbitrary date (or
    reusing this function outside the route's own `week_bounds` call) still
    gets a consistent week.
    """
    bounds = week_bounds(week_start, tz)
    monday = bounds.monday
    sunday = monday + timedelta(days=6)

    local_now = now.astimezone(tz)
    today = local_now.date()
    yesterday = today - timedelta(days=1)

    total_m = business_m = personal_m = unclassified_m = nondeductible_m = 0.0
    counted_trip_count = 0
    business_buckets: dict[tuple[int, int], float] = {}
    day_buckets: dict[date, list[dict]] = {}
    badges: list[MissingTripBadge] = []

    for trip in trips:
        distance_m = float(trip.get("display_distance_m") or 0.0)
        exclusion = trip.get("exclusion")
        category = trip.get("category")

        started_at: datetime = trip["started_at"]
        local_started = started_at.astimezone(tz)
        day = local_started.date()
        day_buckets.setdefault(day, []).append(trip)

        if exclusion == "not_my_vehicle":
            continue

        counted_trip_count += 1
        total_m += distance_m
        state = distance_state(trip)
        if state == "nondeductible":
            nondeductible_m += distance_m
        elif state == "business":
            business_m += distance_m
        elif state == "personal":
            personal_m += distance_m
        else:
            unclassified_m += distance_m

        if not exclusion and category == "business" and distance_m:
            key = (local_started.year, local_started.month)
            business_buckets[key] = business_buckets.get(key, 0.0) + distance_m

        # An acknowledged warning leaves the attention strip, not the trip.
        badge = missing_trip_badge(trip, missing_trip_threshold_m, tz)
        badge = trip_warnings(trip, badge).listed_missing
        if badge is not None:
            badges.append(badge)

    distance = DistanceBreakdown(
        total_m=total_m, business_m=business_m,
        personal_m=personal_m, unclassified_m=unclassified_m,
        nondeductible_m=nondeductible_m,
    )

    deduction_total = 0.0
    deduction_available = True
    carried = None
    for (year, month), meters in business_buckets.items():
        priced = deduction(meters, year, rates, month)
        if priced is None:
            deduction_available = False
            break
        deduction_total += priced
        bucket_carried = carried_rate(rates, year)
        if bucket_carried is not None and (carried is None or year > carried.year):
            carried = bucket_carried
    deduction_estimate = DeductionEstimate(
        amount=deduction_total if deduction_available else None,
        available=deduction_available,
        carried=carried if deduction_available else None,
    )

    day_groups = [
        DayGroup(
            day=day,
            is_today=day == today,
            is_yesterday=day == yesterday,
            trips=sorted(day_buckets[day], key=lambda t: t["started_at"], reverse=True),
        )
        for day in sorted(day_buckets, reverse=True)
    ]

    daily_series = daily_distances(trips, tz, monday, 7)

    attention = None
    if badges:
        attention = AttentionStrip(
            missing_trip_count=len(badges),
            missing_trip_url=badges[0].prefill_url if badges else None,
        )

    current_monday = week_bounds(today, tz).monday
    nav = WeekNav(
        week_start=monday,
        week_end=sunday,
        prev_week_start=monday - timedelta(days=7),
        next_week_start=monday + timedelta(days=7),
        is_current_week=monday == current_monday,
    )

    return WeekDashboard(
        trip_count=counted_trip_count,
        distance=distance,
        daily_series=daily_series,
        expense_total=expense_total,
        deduction=deduction_estimate,
        day_groups=day_groups,
        attention=attention,
        nav=nav,
    )
