"""Review's undo notice says which action it reversed.

The route is called directly with its database helpers replaced, so this
covers the notice the route chooses without a database.
"""
from __future__ import annotations

import asyncio
import functools
from datetime import datetime, timezone
from types import SimpleNamespace

from app.main import make_templates
from app.ui import make_router
from app.ui import review

TZ = timezone.utc


@functools.cache
def _undo_endpoint():
    for route in make_router().routes:
        if getattr(route, "path", None) == "/review/{trip_id}/undo":
            return route.endpoint
    raise AssertionError("undo route missing")


class _ConnectionContext:
    async def __aenter__(self):
        return object()

    async def __aexit__(self, *args):
        return False


class _Pool:
    def connection(self):
        return _ConnectionContext()


def _trip() -> dict:
    return {
        "id": 42, "source": "manual",
        "started_at": datetime(2026, 3, 1, 9, 0, tzinfo=TZ),
        "ended_at": datetime(2026, 3, 1, 9, 20, tzinfo=TZ),
        "display_distance_m": 8046.72, "distance_snapped_m": None, "has_gap": False,
        "category": "unclassified", "exclusion": None, "notes": None, "purpose": None,
        "vehicle_id": None, "vehicle_name": None,
        "start_place_name": None, "start_lat": None, "start_lon": None, "start_address": None,
        "end_place_name": None, "end_lat": None, "end_lon": None, "end_address": None,
    }


def _undo(monkeypatch, kind: str):
    tags = []

    async def position(conn, trip_id):
        return (datetime(2026, 3, 1, 9, 0, tzinfo=TZ), trip_id)

    async def apply_human_tag(conn, trip_id, category):
        tags.append((trip_id, category))

    async def card(conn, filters, cursor, *, inclusive=False):
        assert inclusive
        return {
            "trip": _trip(), "remaining": 1, "state": "card",
            "path_geojson": None, "path_snapped_geojson": None,
        }

    async def no_rows(conn):
        return []

    async def review_count(conn):
        return 1

    monkeypatch.setattr(review, "_trip_position", position)
    monkeypatch.setattr(review, "_apply_human_tag", apply_human_tag)
    monkeypatch.setattr(review, "_fetch_review_card", card)
    monkeypatch.setattr(review, "list_vehicles", no_rows)
    monkeypatch.setattr(review, "_fetch_recent_purposes", no_rows)
    monkeypatch.setattr(review, "_fetch_review_count", review_count)
    request = SimpleNamespace(
        state=SimpleNamespace(account_pool=_Pool(), config=SimpleNamespace(display_tz=TZ)),
        app=SimpleNamespace(state=SimpleNamespace(
            templates=make_templates(SimpleNamespace(display_tz=TZ, app_version="test")),
        )),
    )
    response = asyncio.run(
        _undo_endpoint()(request, 42, kind, "", "", "", {"sub": "test"}, q="", place="")
    )
    return response, tags


def test_undoing_next_says_the_category_was_reset(monkeypatch):
    response, tags = _undo(monkeypatch, "tag")

    assert tags == [(42, "unclassified")]
    notice = response.context["undo_notice"]
    assert "category was reset" in notice
    assert "back in the review queue" not in notice
    # The page script reads this class to announce the notice.
    assert f'<p class="status-message review-undo-notice">{notice}</p>' in response.body.decode()


def test_undoing_skip_says_the_trip_returned_to_the_queue(monkeypatch):
    response, tags = _undo(monkeypatch, "skip")

    assert tags == []
    notice = response.context["undo_notice"]
    assert "back in the review queue" in notice
    assert "category" not in notice
    assert notice in response.body.decode()
