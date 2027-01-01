from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from starlette.responses import Response

from app.auth import require_csrf, require_user
from app.capacity_routes import mark_committed_write
from app.page import _fetch_review_count, render_page, render_template
from app.review_queue import next_review_trip, review_filter
from app.trip_queries import TripFilter
from app.trip_reads import fetch_route_geojson
from app.trip_writes import (
    ManualTripValidationError,
    lock_trip,
    update_locked_trip,
)
from app.vehicles import list_vehicles

from app.ui._common import (
    EXCLUSIONS,
    _fetch_recent_purposes,
    _parse_place_id,
    _parse_vehicle_form,
    _parse_vehicle_id,
    _place_param,
    _url_with_filters,
    parse_date_range,
    set_review_count,
)
from app.ui.trips import _apply_human_tag, _delete_trip_in, _trip_position


# Review's undo notice, by the kind of action undone.
_UNDO_NOTICES = {
    "tag": "Next undone. The category was reset to unclassified.",
    "skip": "Skip undone. The trip is back in the review queue.",
}


def _review_url(
    from_str: str, to_str: str, vehicle_str: str, q_str: str = "", place_str: str = "",
) -> str:
    """`/review` link carrying the current filters. No category param:
    `/review` always pins category to unclassified.
    """
    return _url_with_filters("/review", from_str, to_str, vehicle_str, q_str, place_str)


async def _fetch_review_card(
    conn, filters: TripFilter, cursor: tuple[datetime, int] | None,
    *, inclusive: bool = False,
) -> dict:
    """One review card (or the lack of one): the oldest unclassified trip
    matching the filters, strictly after `cursor` (None = fresh `/review`
    load). `remaining` counts matches at or after the returned trip, so
    "N remaining" includes the trip on screen. `state` distinguishes an
    empty filtered set ("empty": nothing ever matched) from an exhausted
    pass ("done": the cursor ran out but a fresh load would find trips),
    review.html renders the two differently.

    `inclusive=True` switches the cursor comparison to "at or after", so the
    trip named by `cursor` itself can be the one returned. Every advancing
    caller (skip, tag-and-advance, delete) leaves this False, matching the
    "strictly after" contract above; only undo passes `inclusive=True`, with
    the undone trip's own position as cursor, to bring that exact trip back
    to the card instead of the trip after it.
    """
    trip, remaining = await next_review_trip(conn, filters, cursor, inclusive=inclusive)
    if trip is None:
        return {
            "trip": None, "remaining": 0,
            "state": "empty" if cursor is None else "done",
            "path_geojson": None, "path_snapped_geojson": None,
        }
    path_geojson = path_snapped_geojson = None
    if trip["source"] == "detected":
        path_geojson, path_snapped_geojson = await fetch_route_geojson(conn, trip["id"])
    return {
        "trip": trip, "remaining": remaining, "state": "card",
        "path_geojson": path_geojson, "path_snapped_geojson": path_snapped_geojson,
    }


def _posted_unedited(stored: str | None) -> str:
    """What a browser posts back for a stored text value nobody edited. The
    card shows it in a single-line input, which drops line breaks and keeps
    every other character, surrounding spaces included.
    """
    return (stored or "").replace("\r", "").replace("\n", "")


def _edited_text(stored: dict, purpose: str, notes: str) -> dict[str, str]:
    """The card's purpose and notes, without one nobody edited. Stored text
    can hold spaces and line breaks this form would not save (an import keeps
    text as supplied), so writing an untouched value back would change it.
    """
    return {
        name: submitted for name, submitted in (("purpose", purpose), ("notes", notes))
        if submitted != _posted_unedited(stored[name])
    }


async def _save_card_fields(
    conn, trip_id: int, *, purpose: str, notes: str, vehicle_id: int | None, exclusion: str,
) -> bool:
    """Save the card's fields that differ from the stored trip, for the two
    actions that leave it unclassified. Returns whether a row was written.

    Comparing under the row lock keeps these actions authoritative over a
    field save that was in flight.
    """
    stored = await lock_trip(conn, trip_id)
    changes: dict[str, object] = {
        "vehicle_id": vehicle_id, "exclusion": exclusion, **_edited_text(stored, purpose, notes),
    }
    try:
        return await update_locked_trip(conn, trip_id, stored, changes)
    except ManualTripValidationError:
        raise HTTPException(status_code=400, detail="No such vehicle")


def _review_filters(
    request: Request, from_: str, to: str, vehicle: str, q: str = "", place: str = "",
) -> TripFilter:
    """The unclassified-pinned filter every `/review` route shares."""
    tz = request.state.config.display_tz
    from_dt, to_dt = parse_date_range(from_, to, tz)
    return review_filter(from_dt, to_dt, _parse_vehicle_id(vehicle), q, _parse_place_id(place))


async def _render_review_card(
    request: Request, conn, template: str, card: dict,
    from_: str, to: str, vehicle: str, q: str = "", place: str = "", **extra,
):
    """Render a review card with the shared context (vehicles, purpose
    suggestions, current filters) every `/review` route passes identically.
    """
    vehicles = await list_vehicles(conn)
    recent_purposes = await _fetch_recent_purposes(conn)
    if template == "review.html":
        return await render_page(
            request, template,
            {
                **card, "vehicles": vehicles, "recent_purposes": recent_purposes,
                "filter_from": from_, "filter_to": to, "filter_vehicle": vehicle,
                "filter_q": q, "filter_place": place,
                "review_url": _review_url(from_, to, vehicle, q, place),
                "undo_notice": "",
                **extra,
            },
            conn=conn,
        )
    return await render_template(
        request, template,
        {
            **card, "vehicles": vehicles, "recent_purposes": recent_purposes,
            "filter_from": from_, "filter_to": to, "filter_vehicle": vehicle,
            "filter_q": q, "filter_place": place,
            "review_url": _review_url(from_, to, vehicle, q, place),
            "undo_notice": "",
            **extra,
        },
    )


def register(router: APIRouter) -> None:
        @router.get("/review")
        async def review_page(
            request: Request,
            user: dict = Depends(require_user),
            from_: str = Query("", alias="from"),
            to: str = Query(""),
            vehicle: str = Query(""),
            q: str = Query(""),
            place: str = Query(""),
        ):
            place = _place_param(place)
            filters = _review_filters(request, from_, to, vehicle, q, place)
            async with request.state.account_pool.connection() as conn:
                card = await _fetch_review_card(conn, filters, cursor=None)
                return await _render_review_card(
                    request, conn, "review.html", card, from_, to, vehicle, q, place,
                    user=user, csrf=request.session.get("csrf", ""),
                )

        @router.get("/review/card")
        async def review_card(
            request: Request,
            user: dict = Depends(require_user),
            after: int = Query(...),
            from_: str = Query("", alias="from"),
            to: str = Query(""),
            vehicle: str = Query(""),
            q: str = Query(""),
            place: str = Query(""),
        ):
            """Next-card partial, used by Skip. `after` is the currently displayed
            trip's id. Its own `(started_at, id)` becomes the cursor, so a
            skipped trip can't reappear within this pass.
            """
            place = _place_param(place)
            filters = _review_filters(request, from_, to, vehicle, q, place)
            async with request.state.account_pool.connection() as conn:
                cursor = await _trip_position(conn, after)
                card = await _fetch_review_card(conn, filters, cursor)
                return await _render_review_card(
                    request, conn, "_review_card.html", card, from_, to, vehicle, q, place,
                )

        @router.post("/review/{trip_id}/skip", dependencies=[Depends(require_csrf)])
        async def review_skip_trip(
            request: Request,
            trip_id: int,
            purpose: str = Form(""),
            from_: str = Form("", alias="from"),
            to: str = Form(""),
            vehicle: str = Form(""),
            user: dict = Depends(require_user),
            notes: str = Form(""),
            vehicle_id: str = Form(""),
            q: str = Form(""),
            place: str = Form(""),
            exclusion: str = Form(""),
        ):
            """Save visible fields and advance without classifying the trip.

            Carrying every editable value makes Skip authoritative if an
            independent field save is still in flight.
            """
            exclusion = exclusion if isinstance(exclusion, str) else ""
            if exclusion and exclusion not in EXCLUSIONS:
                raise HTTPException(status_code=400, detail="Unknown exclusion")
            place = _place_param(place)
            filters = _review_filters(request, from_, to, vehicle, q, place)
            notes_value = notes if isinstance(notes, str) else ""
            vehicle_value = vehicle_id if isinstance(vehicle_id, str) else ""
            async with request.state.account_pool.connection() as conn:
                position = await _trip_position(conn, trip_id)
                if position is None:
                    raise HTTPException(status_code=404, detail="No such trip")
                written = await _save_card_fields(
                    conn, trip_id, purpose=purpose, notes=notes_value,
                    vehicle_id=_parse_vehicle_form(vehicle_value), exclusion=exclusion,
                )
                card = await _fetch_review_card(conn, filters, cursor=position)
                response = await _render_review_card(
                    request, conn, "_review_card.html", card, from_, to, vehicle, q, place,
                )
            if written:
                mark_committed_write(request)
            return response

        @router.post("/review/{trip_id}/tag", dependencies=[Depends(require_csrf)])
        async def review_tag_trip(
            request: Request,
            trip_id: int,
            category: str = Form(...),
            purpose: str = Form(""),
            from_: str = Form("", alias="from"),
            to: str = Form(""),
            vehicle: str = Form(""),
            user: dict = Depends(require_user),
            notes: str = Form(""),
            vehicle_id: str = Form(""),
            q: str = Form(""),
            place: str = Form(""),
            exclusion: str = Form(""),
        ):
            """Tag-and-advance in one round trip. Unlike
            the list-view `tag_trip`, a review card is by definition unclassified,
            there's nothing to clear, so category is restricted to the two real
            tags. The just-tagged trip's own position becomes the next cursor: it
            has left the unclassified set, so cursor-forward and "next remaining"
            coincide.
            """
            if category not in ("business", "personal"):
                raise HTTPException(status_code=400, detail="Unknown category")
            exclusion = exclusion if isinstance(exclusion, str) else ""
            if exclusion and exclusion not in EXCLUSIONS:
                raise HTTPException(status_code=400, detail="Unknown exclusion")
            place = _place_param(place)
            filters = _review_filters(request, from_, to, vehicle, q, place)
            notes_value = notes if isinstance(notes, str) else ""
            vehicle_value = vehicle_id if isinstance(vehicle_id, str) else ""
            async with request.state.account_pool.connection() as conn:
                position = await _trip_position(conn, trip_id)
                if position is None:
                    raise HTTPException(status_code=404, detail="No such trip")
                stored = await lock_trip(conn, trip_id)
                # Review sets 'human' even when the stored category already
                # matches (a stale card), as tagging always has.
                try:
                    await update_locked_trip(conn, trip_id, stored, {
                        "category": category, "vehicle_id": _parse_vehicle_form(vehicle_value),
                        "exclusion": exclusion, **_edited_text(stored, purpose, notes_value),
                    }, write_unchanged=True, force_human=True)
                except ManualTripValidationError:
                    raise HTTPException(status_code=400, detail="No such vehicle")
                card = await _fetch_review_card(conn, filters, cursor=position)
                response = await _render_review_card(
                    request, conn, "_review_card.html", card, from_, to, vehicle, q, place,
                )
                review_count = await _fetch_review_count(conn)
            return set_review_count(response, review_count)

        @router.post("/review/{trip_id}/exclusion", dependencies=[Depends(require_csrf)])
        async def review_exclude_trip(
            request: Request,
            trip_id: int,
            exclusion: str = Form(""),
            purpose: str = Form(""),
            from_: str = Form("", alias="from"),
            to: str = Form(""),
            vehicle: str = Form(""),
            user: dict = Depends(require_user),
            notes: str = Form(""),
            vehicle_id: str = Form(""),
            q: str = Form(""),
        ):
            exclusion = exclusion if isinstance(exclusion, str) else ""
            if exclusion and exclusion not in EXCLUSIONS:
                raise HTTPException(status_code=400, detail="Unknown exclusion")
            notes_value = notes if isinstance(notes, str) else ""
            vehicle_value = vehicle_id if isinstance(vehicle_id, str) else ""
            async with request.state.account_pool.connection() as conn:
                written = await _save_card_fields(
                    conn, trip_id, purpose=purpose, notes=notes_value,
                    vehicle_id=_parse_vehicle_form(vehicle_value), exclusion=exclusion,
                )
            if written:
                mark_committed_write(request)
            return Response(status_code=204)

        @router.post("/review/{trip_id}/undo", dependencies=[Depends(require_csrf)])
        async def review_undo_trip(
            request: Request,
            trip_id: int,
            kind: str = Form(...),
            from_: str = Form("", alias="from"),
            to: str = Form(""),
            vehicle: str = Form(""),
            user: dict = Depends(require_user),
            q: str = Form(""),
            place: str = Form(""),
        ):
            """Reverse the one action review.html's page script remembers, and
            re-present that trip. One step, client-remembered, lost on reload --
            not the override/audit machinery that backs merge/split/delete undo
            in Settings. That machinery is for structural changes to trips; this
            is taking back the last advance.

            `kind` distinguishes what to reverse, because tag and skip are
            not symmetric. A tag (`review_tag_trip`) wrote `category` and left the
            unclassified set, so undoing it clears `category` back to
            'unclassified' through `_apply_human_tag`, the same clearing path
            the list-view `tag_trip` already uses -- `tag_source` stays 'human'
            on the clear, deliberately (see that function's docstring for why
            that's load-bearing). A skip (`review_skip_trip`) leaves the trip
            in the unclassified set, so undoing it reverses no write and
            leaves every saved visible field alone.

            Either way the trip is re-fetched with `inclusive=True` so it, not
            whatever comes after it, lands back on the card.
            """
            if kind not in ("tag", "skip"):
                raise HTTPException(status_code=400, detail="Unknown undo kind")
            place = _place_param(place)
            filters = _review_filters(request, from_, to, vehicle, q, place)
            async with request.state.account_pool.connection() as conn:
                position = await _trip_position(conn, trip_id)
                if position is None:
                    raise HTTPException(status_code=404, detail="No such trip")
                if kind == "tag":
                    await _apply_human_tag(conn, trip_id, "unclassified")
                card = await _fetch_review_card(
                    conn, filters, cursor=position, inclusive=True,
                )
                response = await _render_review_card(
                    request, conn, "_review_card.html", card, from_, to, vehicle, q, place,
                    undo_notice=_UNDO_NOTICES[kind],
                )
                review_count = await _fetch_review_count(conn) if kind == "tag" else None
            return set_review_count(response, review_count)

        @router.post("/review/{trip_id}/delete", dependencies=[Depends(require_csrf)])
        async def review_delete_trip(
            request: Request,
            trip_id: int,
            from_: str = Form("", alias="from"),
            to: str = Form(""),
            vehicle: str = Form(""),
            user: dict = Depends(require_user),
            q: str = Form(""),
            place: str = Form(""),
        ):
            """Delete the displayed trip and advance beyond its prior position.

            The cursor is captured by `_delete_trip_in` before either deletion
            removes the row, so the review pass continues exactly as tag and
            Skip do, including stable id tie-breaking.
            """
            place = _place_param(place)
            filters = _review_filters(request, from_, to, vehicle, q, place)
            async with request.state.account_pool.connection() as conn:
                position = await _delete_trip_in(conn, trip_id)
                card = await _fetch_review_card(conn, filters, cursor=position)
                response = await _render_review_card(
                    request, conn, "_review_card.html", card, from_, to, vehicle, q, place,
                )
                review_count = await _fetch_review_count(conn)
            return set_review_count(response, review_count)
