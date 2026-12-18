"""DB-backed tests for the limits on place names, vehicle names and place
radius set through the settings forms.

The forms post a whole row, so a limit applies only to a value that changes:
a legacy name or radius that is over a limit still saves when another field
of its row is edited. Portable import is not limited. Same conventions as
tests/test_portable_import_db.py: a bare FastAPI app driven through
httpx.ASGITransport with the CSRF token scraped from a rendered page.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
from datetime import timezone
from html import unescape
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from starlette.middleware.sessions import SessionMiddleware

from app.account_context import account_id
from app.db import make_pool
from app.main import make_templates
from app.portable import make_router as make_portable_router
from app.ui import make_router as make_ui_router
from conftest import reset_account_db
from personal_support import configure_personal_app

TEST_DB = os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(
    not TEST_DB, reason="set TEST_DATABASE_URL to run DB-backed tests"
)

CSRF_RE = re.compile(r'X-CSRF-Token": "([^"]+)"')
LONG_NAME = "N" * 150


def _bare_app(pool) -> FastAPI:
    app = FastAPI()
    app.state.pool = pool
    app.state.config = SimpleNamespace(
        dev_no_auth=True, display_tz=timezone.utc,
        geocode_provider=None, app_version="test", app_git_revision="test",
        portable_import_max_bytes=50 * 1024 * 1024,
    )
    configure_personal_app(app, pool)
    app.state.templates = make_templates(app.state.config)
    app.add_middleware(SessionMiddleware, secret_key="test-secret", same_site="lax", https_only=False)
    app.include_router(make_ui_router())
    app.include_router(make_portable_router())
    return app


def _scenario(coro_factory) -> None:
    async def run():
        pool = make_pool(TEST_DB)
        await pool.open(wait=True)
        try:
            owned = await reset_account_db(pool)
            transport = httpx.ASGITransport(app=_bare_app(owned))
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                page = await client.get("/settings")
                client.headers["X-CSRF-Token"] = CSRF_RE.search(page.text).group(1)
                await coro_factory(owned, client)
        finally:
            await pool.close()

    asyncio.run(run())


async def _add_place(pool, name: str, radius_m: float) -> int:
    async with pool.connection() as conn:
        cur = await conn.execute(
            "INSERT INTO places (account_id, name, kind, geom, radius_m) "
            "VALUES (%s, %s, 'other', ST_SetSRID(ST_MakePoint(-122.3, 47.6), 4326)::geography, %s) "
            "RETURNING id",
            (account_id(conn), name, radius_m),
        )
        return (await cur.fetchone())[0]


async def _add_vehicle(pool, name: str) -> int:
    async with pool.connection() as conn:
        cur = await conn.execute(
            "INSERT INTO vehicles (account_id, name) VALUES (%s, %s) RETURNING id",
            (account_id(conn), name),
        )
        return (await cur.fetchone())[0]


async def _place(pool, place_id: int) -> tuple[str, str, float]:
    async with pool.connection() as conn:
        cur = await conn.execute(
            "SELECT name, kind::text, radius_m FROM places WHERE id = %s", (place_id,)
        )
        return await cur.fetchone()


async def _vehicle_name(pool, vehicle_id: int) -> str:
    async with pool.connection() as conn:
        cur = await conn.execute("SELECT name FROM vehicles WHERE id = %s", (vehicle_id,))
        return (await cur.fetchone())[0]


def _place_form(name="Depot", kind="other", radius="150") -> dict:
    return {"name": name, "kind": kind, "lat": "47.6", "lon": "-122.3", "radius_m": radius}


def _row_inputs(page_html: str, row_id: str) -> dict[str, str]:
    """The named inputs and selected option of one settings table row, as a
    browser would post them from the rendered page."""
    row = page_html.split(f'<tr id="{row_id}"', 1)[1].split("</tr>", 1)[0]
    values = {
        name: unescape(value)
        for name, value in re.findall(r'<input[^>]*name="([^"]+)"[^>]*value="([^"]*)"', row)
    }
    selected = re.search(r'<select name="([^"]+)">.*?<option value="([^"]*)"\s+selected', row, re.S)
    if selected:
        values[selected.group(1)] = selected.group(2)
    return values


@pytest.mark.parametrize("radius", ["5000.5", "5001", "100000", "1e300", "0.99", "0.5", "1e-50", "0", "-5"])
def test_place_radius_outside_one_meter_to_five_kilometers_is_refused(radius):
    async def run(pool, client):
        place_id = await _add_place(pool, "Depot", 150)

        update = await client.post(f"/places/{place_id}/update", data=_place_form(radius=radius))
        assert update.status_code == 400
        assert "Radius must be between 1 m and 5 km" in update.json()["detail"]
        assert await _place(pool, place_id) == ("Depot", "other", 150.0)

        create = await client.post("/places", data=_place_form(name="Fresh", radius=radius))
        assert create.status_code == 400
        assert "Radius must be between 1 m and 5 km" in create.json()["detail"]
        async with pool.connection() as conn:
            cur = await conn.execute("SELECT count(*) FROM places WHERE name = 'Fresh'")
            assert (await cur.fetchone())[0] == 0

    _scenario(run)


@pytest.mark.parametrize("radius", ["1", "1.5", "5000"])
def test_place_radius_at_or_inside_the_limits_saves(radius):
    async def run(pool, client):
        place_id = await _add_place(pool, "Depot", 150)

        update = await client.post(f"/places/{place_id}/update", data=_place_form(radius=radius))
        assert update.status_code == 204
        assert (await _place(pool, place_id))[2] == float(radius)

        create = await client.post("/places", data=_place_form(name="Fresh", radius=radius))
        assert create.status_code == 204

    _scenario(run)


@pytest.mark.parametrize("legacy_radius", [150.5, 0.1, 0.3, 9000.25, 5000.0001, 1.0e20])
def test_legacy_radius_saves_unchanged_through_the_rendered_row(legacy_radius):
    async def run(pool, client):
        place_id = await _add_place(pool, "Depot", legacy_radius)
        _, _, stored = await _place(pool, place_id)

        page = await client.get("/settings")
        inputs = _row_inputs(page.text, f"place-{place_id}")
        # Another field of the row is edited; the rest is posted as rendered.
        inputs["kind"] = "work"
        update = await client.post(f"/places/{place_id}/update", data=inputs)
        assert update.status_code == 204

        name, kind, radius_m = await _place(pool, place_id)
        assert (name, kind) == ("Depot", "work")
        assert radius_m == stored

    _scenario(run)


def test_legacy_radius_changed_to_another_out_of_range_value_is_refused():
    async def run(pool, client):
        place_id = await _add_place(pool, "Depot", 9000.25)

        refused = await client.post(f"/places/{place_id}/update", data=_place_form(radius="9000.5"))
        assert refused.status_code == 400
        assert (await _place(pool, place_id))[2] == 9000.25

        saved = await client.post(f"/places/{place_id}/update", data=_place_form(radius="200"))
        assert saved.status_code == 204
        assert (await _place(pool, place_id))[2] == 200.0

    _scenario(run)


@pytest.mark.parametrize("stored, wanted", [(5000.0, "5000.0001"), (1.0, "0.99999999")])
def test_radius_just_past_a_limit_is_refused_even_when_it_rounds_to_the_stored_value(stored, wanted):
    async def run(pool, client):
        place_id = await _add_place(pool, "Depot", stored)

        refused = await client.post(f"/places/{place_id}/update", data=_place_form(radius=wanted))
        assert refused.status_code == 400
        assert "Radius must be between 1 m and 5 km" in refused.json()["detail"]
        assert (await _place(pool, place_id))[2] == stored

    _scenario(run)


def test_settings_row_shows_the_stored_radius_as_it_is():
    async def run(pool, client):
        place_id = await _add_place(pool, "Depot", 150.5)
        page = await client.get("/settings")
        assert _row_inputs(page.text, f"place-{place_id}")["radius_m"] == "150.5"

    _scenario(run)


def test_place_name_over_100_characters_is_refused_only_when_it_changes():
    async def run(pool, client):
        place_id = await _add_place(pool, LONG_NAME, 150)

        # Unchanged, and unchanged but for surrounding spaces: still saves.
        same = await client.post(f"/places/{place_id}/update", data=_place_form(name=LONG_NAME, kind="work"))
        assert same.status_code == 204
        assert await _place(pool, place_id) == (LONG_NAME, "work", 150.0)

        spaced = await client.post(
            f"/places/{place_id}/update", data=_place_form(name=f"  {LONG_NAME}  ", kind="home"),
        )
        assert spaced.status_code == 204
        assert await _place(pool, place_id) == (LONG_NAME, "home", 150.0)

        # Any other over-length name, longer or shorter, is refused.
        for changed in (LONG_NAME + "x", "M" * 101):
            refused = await client.post(f"/places/{place_id}/update", data=_place_form(name=changed))
            assert refused.status_code == 400
            assert "100 characters" in refused.json()["detail"]
        assert (await _place(pool, place_id))[0] == LONG_NAME

        # A name of 100 characters, after trimming, is fine; so is shortening.
        exact = await client.post(f"/places/{place_id}/update", data=_place_form(name=f" {'M' * 100} "))
        assert exact.status_code == 204
        assert (await _place(pool, place_id))[0] == "M" * 100

    _scenario(run)


def test_new_place_name_is_capped_at_100_characters_after_trimming():
    async def run(pool, client):
        refused = await client.post("/places", data=_place_form(name="P" * 101))
        assert refused.status_code == 400
        assert "100 characters" in refused.json()["detail"]

        accepted = await client.post("/places", data=_place_form(name=f" {'P' * 100} "))
        assert accepted.status_code == 204
        async with pool.connection() as conn:
            cur = await conn.execute("SELECT name FROM places")
            assert [row[0] for row in await cur.fetchall()] == ["P" * 100]

    _scenario(run)


def test_vehicle_name_over_100_characters_is_refused_only_when_it_changes():
    async def run(pool, client):
        vehicle_id = await _add_vehicle(pool, LONG_NAME)
        base = {"make": "Ford", "model": "", "plate": ""}

        same = await client.post(
            f"/settings/vehicles/{vehicle_id}/update", data={**base, "name": LONG_NAME},
        )
        assert same.status_code == 200
        spaced = await client.post(
            f"/settings/vehicles/{vehicle_id}/update", data={**base, "name": f"  {LONG_NAME} ", "plate": "ABC"},
        )
        assert spaced.status_code == 200
        assert await _vehicle_name(pool, vehicle_id) == LONG_NAME

        refused = await client.post(
            f"/settings/vehicles/{vehicle_id}/update", data={**base, "name": LONG_NAME + "x"},
        )
        assert refused.status_code == 400
        assert "100 characters" in refused.json()["detail"]
        assert await _vehicle_name(pool, vehicle_id) == LONG_NAME

        exact = await client.post(
            f"/settings/vehicles/{vehicle_id}/update", data={**base, "name": f" {'V' * 100} "},
        )
        assert exact.status_code == 200
        assert await _vehicle_name(pool, vehicle_id) == "V" * 100

    _scenario(run)


def test_new_vehicle_name_is_capped_at_100_characters_after_trimming():
    async def run(pool, client):
        refused = await client.post("/settings/vehicles", data={"name": "V" * 101})
        assert refused.status_code == 400
        assert "100 characters" in refused.json()["detail"]

        accepted = await client.post("/settings/vehicles", data={"name": f" {'V' * 100} "})
        assert accepted.status_code == 200
        async with pool.connection() as conn:
            cur = await conn.execute("SELECT count(*) FROM vehicles WHERE name = %s", ("V" * 100,))
            assert (await cur.fetchone())[0] == 1

    _scenario(run)


def test_import_with_long_names_and_unlimited_radii_still_imports():
    async def run(pool, client):
        bundle = {
            "format": "odograph-portable", "format_version": 2, "schema_version": 25,
            "exported_at": "2026-08-05T00:00:00+00:00",
            "vehicles": [{
                "$id": 1, "name": "V" * 150, "make": None, "model": None, "plate": None,
                "is_default": True, "active": True,
            }],
            "places": [
                {"$id": 1, "name": "P" * 150, "kind": "home", "lat": 47.6, "lon": -122.3, "radius_m": 9000.25},
                {"$id": 2, "name": "Q" * 120, "kind": "work", "lat": 47.7, "lon": -122.4, "radius_m": 0.5},
            ],
            "tag_rules": [], "mileage_rates": [], "trips": [], "expenses": [], "odometer_readings": [],
            "settings": {"auto_assign_default_vehicle": False, "display_tz": "UTC"},
        }
        csrf = client.headers["X-CSRF-Token"]
        files = {"file": ("bundle.json", json.dumps(bundle).encode("utf-8"), "application/json")}
        response = await client.post("/settings/import/data", data={"csrf_token": csrf}, files=files)
        assert response.status_code == 200
        assert response.json()["ok"] is True

        async with pool.connection() as conn:
            cur = await conn.execute("SELECT name, radius_m FROM places ORDER BY name")
            assert await cur.fetchall() == [("P" * 150, 9000.25), ("Q" * 120, 0.5)]
            cur = await conn.execute("SELECT name FROM vehicles")
            assert [row[0] for row in await cur.fetchall()] == ["V" * 150]

    _scenario(run)
