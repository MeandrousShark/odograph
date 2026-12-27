from __future__ import annotations

from datetime import date, datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from psycopg import errors
from psycopg.rows import dict_row

from app.account_context import account_id
from app.auth import require_admin, require_csrf, require_user
from app.page import render_page, render_template
from app.db import _fetch_schema_version
from app.detector.runner import DETECTOR_VERSION
from app.diagnose import build_report, run_connectivity_checks
from app.odometer import OdometerReading, reconcile
from app.rates import MAX_ODOMETER_M, METERS_PER_MILE, YearRate, carried_rate
from app.trip_queries import DISPLAY_DISTANCE_SQL
from app.validation import NTFY_TOPIC_HINT, is_valid_ntfy_topic, parse_finite_number
from app.vehicles import (
    VEHICLE_NAME_MAX_LENGTH,
    create_vehicle,
    deactivate_vehicle,
    get_auto_assign_default_vehicle,
    list_vehicles,
    set_auto_assign_default_vehicle,
    set_default_vehicle,
    update_vehicle,
)

from app.ui._common import _redirect_back
from app.ui.places import _fetch_boundary_overrides_rows, _fetch_places_rows, _fetch_rules_rows

_VEHICLE_NAME_DETAIL = f"Name must be {VEHICLE_NAME_MAX_LENGTH} characters or fewer"


async def _fetch_rates_rows(conn) -> list[dict]:
    cur = conn.cursor(row_factory=dict_row)
    await cur.execute(
        "SELECT year, rate_per_mi::float AS rate_per_mi, "
        " rate_h2_per_mi::float AS rate_h2_per_mi, h2_start_month "
        "FROM mileage_rates WHERE account_id = %s ORDER BY year DESC", (account_id(conn),)
    )
    rows = await cur.fetchall()
    return rows


# A rate above this is far past any IRS mileage rate, so it is held for
# confirmation: it is nearly always cents typed where dollars belong.
HIGH_RATE_PER_MI = 5.0
RATE_YEAR_MIN, RATE_YEAR_MAX = 1, 9999


def _suggested_rate(rate: float) -> str:
    """The rate read as cents, with at least two decimals ("70" -> "0.70")."""
    text = f"{rate / 100:.4f}"
    whole, frac = text.split(".")
    return f"{whole}.{frac.rstrip('0').ljust(2, '0')}"


def _high_rate_notices(rate: float, h2_rate: float | None) -> list[str]:
    notices = []
    for value, label in ((rate, "per mile"), (h2_rate, "per mile (second half)")):
        if value is not None and value > HIGH_RATE_PER_MI:
            notices.append(
                f"${value:.4f} {label} is unusually high. "
                f"Did you mean {_suggested_rate(value)}?"
            )
    return notices


def _current_year_carried(rows: list[dict], tz):
    """The rates table's note when this year has no rate of its own and is
    priced with an earlier one, built from the rows the table shows."""
    rates = {
        row["year"]: YearRate(row["rate_per_mi"], row["rate_h2_per_mi"], row["h2_start_month"])
        for row in rows
    }
    return carried_rate(rates, datetime.now(tz).year)


async def _fetch_odometer_context(conn) -> list[dict]:
    """One entry per vehicle (active + inactive, like `_vehicles_table.html`
    itself), each with its readings (newest first) and, once it has >=2,
    the `ReconInterval` table between them. Grouped in Python rather than
    with a per-vehicle query or a window-function join: the vehicle/reading
    counts here are small, and this keeps `app.odometer.reconcile` (the
    part that actually needs to be correct) entirely out of SQL.
    """
    vehicles = await list_vehicles(conn, include_inactive=True)

    reading_cur = conn.cursor(row_factory=dict_row)
    await reading_cur.execute(
        "SELECT id, vehicle_id, recorded_at, odometer_m, note "
        "FROM odometer_readings WHERE account_id = %s ORDER BY recorded_at", (account_id(conn),)
    )
    readings_by_vehicle: dict[int, list[dict]] = {}
    for row in await reading_cur.fetchall():
        readings_by_vehicle.setdefault(row["vehicle_id"], []).append(row)

    # Every trip with a vehicle, not just the report year. This view is a
    # running ledger, unlike the annual report's year-scoped coverage.
    trip_cur = conn.cursor(row_factory=dict_row)
    await trip_cur.execute(
        f"SELECT vehicle_id, started_at, {DISPLAY_DISTANCE_SQL} AS display_distance_m "
        "FROM trips WHERE account_id = %s AND vehicle_id IS NOT NULL "
        "AND exclusion IS DISTINCT FROM 'not_my_vehicle'", (account_id(conn),)
    )
    trips_by_vehicle: dict[int, list[tuple]] = {}
    for row in await trip_cur.fetchall():
        trips_by_vehicle.setdefault(row["vehicle_id"], []).append(
            (row["started_at"], row["display_distance_m"])
        )

    result = []
    for vehicle in vehicles:
        rows = readings_by_vehicle.get(vehicle["id"], [])
        readings = [OdometerReading(r["recorded_at"], r["odometer_m"]) for r in rows]
        recon = reconcile(readings, trips_by_vehicle.get(vehicle["id"], []))
        result.append({
            "vehicle": vehicle,
            "readings": list(reversed(rows)),
            "intervals": recon.intervals,
        })
    return result


async def _render_vehicles_table(request: Request, conn):
    vehicles = await list_vehicles(conn, include_inactive=True)
    return await render_template(
        request, "_vehicles_table.html", {"vehicles": vehicles}
    )


async def _render_odometer_table(request: Request, conn):
    vehicles = await list_vehicles(conn, include_inactive=True)
    odometer = await _fetch_odometer_context(conn)
    return await render_template(
        request, "_odometer_table.html", {"vehicles": vehicles, "odometer": odometer}
    )


async def _fetch_device_fixes(conn) -> list[dict]:
    """One row per tracking device that has ever posted a point, so a
    misconfigured phone (wrong tid, stale credentials, app killed by the OS)
    is visible on the Settings page instead of only showing up once trips
    stop appearing. Grouped by tracking_device_id, the device's durable
    identity, not by the payload's tid (`points.device`): a device's tid can
    change without it becoming a new device, and grouping by both used to
    split one device into two rows. The device's current name comes from
    `tracking_devices`; the most recent tid is kept as a secondary detail.
    Aggregate over the `(account_id, tracking_device_id, recorded_at)` index
    -- no per-device query loop needed at this scale.
    """
    cur = conn.cursor(row_factory=dict_row)
    await cur.execute(
        "SELECT p.tracking_device_id, td.label AS device_label, "
        "(SELECT latest.device FROM points latest WHERE latest.account_id = p.account_id "
        "AND latest.tracking_device_id = p.tracking_device_id "
        "ORDER BY latest.recorded_at DESC LIMIT 1) AS latest_tid, "
        "max(p.received_at) AS newest_received_at, max(p.recorded_at) AS newest_recorded_at, "
        "count(*) AS point_count "
        "FROM points p JOIN tracking_devices td "
        "ON td.account_id = p.account_id AND td.id = p.tracking_device_id "
        "WHERE p.account_id = %s "
        "GROUP BY p.account_id, p.tracking_device_id, td.label "
        "ORDER BY td.label, p.tracking_device_id",
        (account_id(conn),),
    )
    return await cur.fetchall()


_NOTIFICATION_ASSIGNMENTS = (
    "ntfy_topic = %s, email_to = %s, nudge_weekly_hour = %s, odometer_reminder_requested = %s, "
    "odometer_reminder_hour = %s, email_weekly_nudge = %s, email_monthly_summary = %s, "
    "email_filing_reminder = %s, email_odometer_reminder = %s, email_digest_hour = %s, "
    "email_filing_reminder_mmdd = %s"
)


def _valid_timezone(display_timezone: str) -> str:
    timezone_name = display_timezone.strip()
    try:
        ZoneInfo(timezone_name)
    except (ValueError, ZoneInfoNotFoundError):
        raise HTTPException(status_code=400, detail="Invalid time zone")
    return timezone_name


def _valid_notifications(
    ntfy_topic: str, email_to: str, nudge_weekly_hour: int, odometer_reminder_requested: str,
    odometer_reminder_hour: int, email_weekly_nudge: str, email_monthly_summary: str,
    email_filing_reminder: str, email_odometer_reminder: str, email_digest_hour: int,
    email_filing_reminder_mmdd: str,
) -> tuple:
    """Values in `_NOTIFICATION_ASSIGNMENTS` order."""
    try:
        month, day = map(int, email_filing_reminder_mmdd.split("-"))
        date(2000, month, day)
    except (ValueError, TypeError):
        raise HTTPException(status_code=400, detail="Invalid reminder month and day")
    if any(char in email_to or char in ntfy_topic for char in "\r\n"):
        raise HTTPException(status_code=400, detail="Invalid notification destination")
    ntfy_topic = ntfy_topic.strip()
    if ntfy_topic and not is_valid_ntfy_topic(ntfy_topic):
        raise HTTPException(status_code=400, detail=f"Invalid ntfy topic: {NTFY_TOPIC_HINT}")
    return (
        ntfy_topic, email_to.strip(), nudge_weekly_hour, odometer_reminder_requested == "1",
        odometer_reminder_hour, email_weekly_nudge == "1", email_monthly_summary == "1",
        email_filing_reminder == "1", email_odometer_reminder == "1", email_digest_hour,
        f"{month:02d}-{day:02d}",
    )


def register(router: APIRouter) -> None:
        @router.get("/settings")
        async def settings_page(request: Request, user: dict = Depends(require_user)):
            async with request.state.account_pool.connection() as conn:
                db_rates = await _fetch_rates_rows(conn)
                # include_inactive=True: unlike the trip-assignment pickers, the
                # settings table is where a deactivated vehicle is managed, so it
                # must stay visible here even though it's dropped elsewhere.
                vehicles = await list_vehicles(conn, include_inactive=True)
                auto_assign_default_vehicle = await get_auto_assign_default_vehicle(conn)
                odometer = await _fetch_odometer_context(conn)
                places = await _fetch_places_rows(conn)
                rules = await _fetch_rules_rows(conn, places)
                boundary_overrides = await _fetch_boundary_overrides_rows(conn)
                device_fixes = await _fetch_device_fixes(conn)
                schema_version = await _fetch_schema_version(conn)
            cfg = request.state.config
            # A second, independent report -- built from its own pool borrows,
            # same as every other fetch above -- rather than folding into the
            # small `diagnostics` dict below: that dict's exact shape is a
            # long-standing contract (tests/test_version_identity.py), and the
            # config-presence/worker/migration detail here is new, additive
            # content, not a replacement for it.
            diagnostics_report = (
                await build_report(request.app.state.config, request.state.account_pool, request.app.state)
                if user["is_admin"] else None
            )
            return await render_page(
                request, "settings.html",
                {
                    "preferences": request.state.account_settings,
                    "rates": db_rates, "vehicles": vehicles, "odometer": odometer,
                    "rates_carried": _current_year_carried(db_rates, cfg.display_tz),
                    "auto_assign_default_vehicle": auto_assign_default_vehicle,
                    "places": places, "rules": rules,
                    "boundary_overrides": boundary_overrides,
                    "device_fixes": device_fixes,
                    "user": user, "csrf": request.session.get("csrf", ""),
                    "geocode_enabled": cfg.geocode_provider is not None,
                    "diagnostics": {
                        "app_version": cfg.app_version,
                        "git_revision": cfg.app_git_revision,
                        "schema_version": schema_version,
                        "detector_version": DETECTOR_VERSION,
                    },
                    "diagnostics_report": diagnostics_report,
                    "connectivity": None,
                },
            )

        @router.post("/settings/preferences/timezone", dependencies=[Depends(require_csrf)])
        async def update_timezone(
            request: Request,
            display_timezone: str = Form(..., max_length=128),
            user: dict = Depends(require_user),
        ):
            timezone_name = _valid_timezone(display_timezone)
            async with request.state.account_pool.connection() as conn:
                await conn.execute(
                    "UPDATE account_settings SET display_tz = %s, updated_at = now() WHERE account_id = %s",
                    (timezone_name, account_id(conn)),
                )
            request.state._capacity_mutation_committed = True
            return _redirect_back(request)

        @router.post("/settings/preferences/notifications", dependencies=[Depends(require_csrf)])
        async def update_notifications(
            request: Request,
            ntfy_topic: str = Form("", max_length=200),
            email_to: str = Form("", max_length=512),
            nudge_weekly_hour: int = Form(18, ge=0, le=23),
            odometer_reminder_requested: str = Form(""),
            odometer_reminder_hour: int = Form(9, ge=0, le=23),
            email_weekly_nudge: str = Form(""),
            email_monthly_summary: str = Form(""),
            email_filing_reminder: str = Form(""),
            email_odometer_reminder: str = Form(""),
            email_digest_hour: int = Form(9, ge=0, le=23),
            email_filing_reminder_mmdd: str = Form("01-15", max_length=5),
            user: dict = Depends(require_user),
        ):
            notifications = _valid_notifications(
                ntfy_topic, email_to, nudge_weekly_hour, odometer_reminder_requested,
                odometer_reminder_hour, email_weekly_nudge, email_monthly_summary,
                email_filing_reminder, email_odometer_reminder, email_digest_hour,
                email_filing_reminder_mmdd,
            )
            async with request.state.account_pool.connection() as conn:
                await conn.execute(
                    f"UPDATE account_settings SET {_NOTIFICATION_ASSIGNMENTS}, "
                    "updated_at = now() WHERE account_id = %s",
                    (*notifications, account_id(conn)),
                )
            request.state._capacity_mutation_committed = True
            return _redirect_back(request)

        @router.post("/settings/diagnostics/check", dependencies=[Depends(require_csrf)])
        async def check_diagnostics_connectivity(request: Request, user: dict = Depends(require_admin)):
            """The D6 "check now" control: OSRM/geocoder/ntfy/SMTP reachability
            is probed only in direct response to this explicit POST, never on a
            timer or from a plain page load -- see app/diagnose.py's module
            docstring for why a background prober was rejected.
            """
            cfg = request.state.config
            connectivity = await run_connectivity_checks(cfg, serving=True,
                geocode_pacer=request.app.state.geocode_pacer)
            return await render_template(
                request, "_diagnostics_connectivity.html", {"connectivity": connectivity},
            )

        @router.post("/settings/vehicles", dependencies=[Depends(require_csrf)])
        async def add_vehicle(
            request: Request,
            name: str = Form(...),
            make: str = Form(""),
            model: str = Form(""),
            plate: str = Form(""),
            is_default: str = Form(""),
            user: dict = Depends(require_user),
        ):
            name = name.strip()
            if not name:
                raise HTTPException(status_code=400, detail="Name required")
            if len(name) > VEHICLE_NAME_MAX_LENGTH:
                raise HTTPException(status_code=400, detail=_VEHICLE_NAME_DETAIL)
            async with request.state.account_pool.connection() as conn:
                await create_vehicle(
                    conn, name, make.strip() or None, model.strip() or None,
                    plate.strip() or None, is_default=(is_default == "1"),
                )
                return await _render_vehicles_table(request, conn)

        @router.post("/settings/vehicles/{vehicle_id}/update", dependencies=[Depends(require_csrf)])
        async def edit_vehicle(
            request: Request,
            vehicle_id: int,
            name: str = Form(...),
            make: str = Form(""),
            model: str = Form(""),
            plate: str = Form(""),
            user: dict = Depends(require_user),
        ):
            name = name.strip()
            if not name:
                raise HTTPException(status_code=400, detail="Name required")
            async with request.state.account_pool.connection() as conn:
                # The row posts its whole name, so one over the limit but
                # unchanged (saved before the limit, or imported) still saves.
                if len(name) > VEHICLE_NAME_MAX_LENGTH:
                    cur = await conn.execute(
                        "SELECT name FROM vehicles WHERE id = %s AND account_id = %s FOR UPDATE",
                        (vehicle_id, account_id(conn)),
                    )
                    stored = await cur.fetchone()
                    if stored is None or name != stored[0].strip():
                        raise HTTPException(status_code=400, detail=_VEHICLE_NAME_DETAIL)
                await update_vehicle(
                    conn, vehicle_id, name, make.strip() or None,
                    model.strip() or None, plate.strip() or None,
                )
                return await _render_vehicles_table(request, conn)

        @router.post("/settings/vehicles/{vehicle_id}/default", dependencies=[Depends(require_csrf)])
        async def make_vehicle_default(
            request: Request, vehicle_id: int, user: dict = Depends(require_user)
        ):
            async with request.state.account_pool.connection() as conn:
                await set_default_vehicle(conn, vehicle_id)
                return await _render_vehicles_table(request, conn)

        @router.post("/settings/vehicles/{vehicle_id}/deactivate", dependencies=[Depends(require_csrf)])
        async def deactivate_vehicle_route(
            request: Request, vehicle_id: int, user: dict = Depends(require_user)
        ):
            async with request.state.account_pool.connection() as conn:
                await deactivate_vehicle(conn, vehicle_id)
                return await _render_vehicles_table(request, conn)

        @router.post("/settings/vehicles/auto_assign", dependencies=[Depends(require_csrf)])
        async def set_auto_assign_default_vehicle_route(
            request: Request,
            auto_assign_default_vehicle: str = Form(""),
            user: dict = Depends(require_user),
        ):
            # An unchecked HTML checkbox submits nothing at all, so absence must
            # read as false -- there is no "unset" value to distinguish from off.
            async with request.state.account_pool.connection() as conn:
                await set_auto_assign_default_vehicle(
                    conn, auto_assign_default_vehicle == "1"
                )
            return _redirect_back(request)

        @router.post("/settings/odometer", dependencies=[Depends(require_csrf)])
        async def add_odometer_reading(
            request: Request,
            vehicle_id: int = Form(...),
            date: str = Form(...),
            time: str = Form("00:00"),
            value: float = Form(...),
            note: str = Form(""),
            user: dict = Depends(require_user),
        ):
            """Same date/time parse path and mi->meters conversion as
            `add_manual_trip`, so a 100 mi entry stores 160934.4 m, one
            canonical-meters convention across the whole app.
            """
            tz = request.state.config.display_tz
            try:
                recorded_at = datetime.fromisoformat(f"{date}T{time}").replace(tzinfo=tz)
            except ValueError:
                raise HTTPException(status_code=400, detail="Invalid date/time")
            # parse_finite_number(minimum=0) alone would newly accept 0, so the
            # strict "> 0" check stays separate from the finite check.
            parsed_value = parse_finite_number(value)
            if parsed_value is None or parsed_value <= 0:
                raise HTTPException(status_code=400, detail="Invalid odometer value")
            odometer_m = parsed_value * METERS_PER_MILE
            # Also catches a finite entry that overflows to infinity in meters.
            if odometer_m > MAX_ODOMETER_M:
                raise HTTPException(status_code=400, detail="Invalid odometer value")

            async with request.state.account_pool.connection() as conn:
                try:
                    await conn.execute(
                        "INSERT INTO odometer_readings (account_id, vehicle_id, recorded_at, odometer_m, note) "
                        "VALUES (%s, %s, %s, %s, %s)",
                        (account_id(conn), vehicle_id, recorded_at, odometer_m, note.strip() or None),
                    )
                except errors.ForeignKeyViolation:
                    raise HTTPException(status_code=400, detail="No such vehicle")
                except errors.UniqueViolation:
                    raise HTTPException(status_code=400, detail="A reading already exists at that date/time")
                return await _render_odometer_table(request, conn)

        @router.post("/settings/odometer/{reading_id}/delete", dependencies=[Depends(require_csrf)])
        async def delete_odometer_reading(
            request: Request, reading_id: int, user: dict = Depends(require_user)
        ):
            async with request.state.account_pool.connection() as conn:
                await conn.execute("DELETE FROM odometer_readings WHERE id = %s AND account_id = %s", (reading_id, account_id(conn)))
                return await _render_odometer_table(request, conn)

        @router.post("/settings/rates", dependencies=[Depends(require_csrf)])
        async def upsert_rate(
            request: Request,
            year: int = Form(...),
            rate_per_mi: float = Form(...),
            mid_year: str = Form(""),
            rate_h2_per_mi: str = Form(""),
            h2_start_month: int = Form(7),
            confirm_high_rate: str = Form(""),
            user: dict = Depends(require_user),
        ):
            if not (RATE_YEAR_MIN <= year <= RATE_YEAR_MAX):
                raise HTTPException(
                    status_code=400,
                    detail=f"Year must be between {RATE_YEAR_MIN} and {RATE_YEAR_MAX}",
                )
            parsed_rate = parse_finite_number(rate_per_mi)
            if parsed_rate is None or parsed_rate <= 0:
                raise HTTPException(status_code=400, detail="Rate must be positive")
            rate_per_mi = parsed_rate
            # Mid-year change is opt-in per year: when the toggle is off the year
            # keeps a single flat rate (both split columns NULL). When on, a valid
            # second-half rate and month are required (DB CHECK enforces the pair).
            h2_rate = None
            h2_month = None
            if mid_year == "1":
                try:
                    h2_rate = float(rate_h2_per_mi)
                except (TypeError, ValueError):
                    raise HTTPException(
                        status_code=400,
                        detail="Second-half rate is required when mid-year change is on",
                    )
                parsed_h2_rate = parse_finite_number(h2_rate)
                if parsed_h2_rate is None or parsed_h2_rate <= 0:
                    raise HTTPException(status_code=400, detail="Second-half rate must be positive")
                h2_rate = parsed_h2_rate
                if not (1 <= h2_start_month <= 12):
                    raise HTTPException(status_code=400, detail="Invalid mid-year start month")
                h2_month = h2_start_month
            notices = _high_rate_notices(rate_per_mi, h2_rate)
            if notices and confirm_high_rate != "1":
                # A 4xx would not swap into the table, so the held save is a
                # 200 that re-renders it with the notice and a confirm button.
                async with request.state.account_pool.connection() as conn:
                    db_rates = await _fetch_rates_rows(conn)
                return await render_template(
                    request, "_rates_table.html", {
                        "rates": db_rates,
                        "rates_carried": _current_year_carried(db_rates, request.state.config.display_tz),
                        "rate_confirm": {
                            "notices": notices, "year": year,
                            "rate_per_mi": repr(rate_per_mi),
                            "mid_year": "1" if h2_rate is not None else "",
                            "rate_h2_per_mi": repr(h2_rate) if h2_rate is not None else "",
                            "h2_start_month": h2_month or h2_start_month,
                        },
                    },
                )
            async with request.state.account_pool.connection() as conn:
                await conn.execute(
                    "INSERT INTO mileage_rates (account_id, year, rate_per_mi, rate_h2_per_mi, h2_start_month)"
                    " VALUES (%s, %s, %s, %s, %s)"
                    " ON CONFLICT (account_id, year) DO UPDATE SET"
                    " rate_per_mi = EXCLUDED.rate_per_mi,"
                    " rate_h2_per_mi = EXCLUDED.rate_h2_per_mi,"
                    " h2_start_month = EXCLUDED.h2_start_month, updated_at = now()",
                    (account_id(conn), year, rate_per_mi, h2_rate, h2_month),
                )
                db_rates = await _fetch_rates_rows(conn)
            request.state._capacity_mutation_committed = True
            return await render_template(
                request, "_rates_table.html", {
                    "rates": db_rates,
                    "rates_carried": _current_year_carried(db_rates, request.state.config.display_tz),
                },
            )
