"""The place page and the Review count through the real application: the
page's own token on every row action, keyset paging, the totals fragment, and
which writes say the Review count may have changed."""
from __future__ import annotations

import ast
from dataclasses import replace
from datetime import datetime, timedelta
import html
from pathlib import Path
import re
from zoneinfo import ZoneInfo

import pytest

from app.account_context import account_id
from test_api_trips_db import OTHER, TEST_DB, TZ_NAME, _run

pytestmark = pytest.mark.skipif(not TEST_DB, reason="requires disposable PostGIS")
TZ = ZoneInfo(TZ_NAME)
APP = Path(__file__).parents[1] / "app"
YEAR = 2025
PAGE_SIZE = 3
MILE = 1609.344


def _at(*args):
    return datetime(YEAR, *args, tzinfo=TZ)


async def _place(state, name="Office", account=None) -> int:
    async with state.pools[account or state.owner].connection() as conn:
        cur = await conn.execute(
            "INSERT INTO places (account_id, name, kind, geom, radius_m) VALUES (%s, %s, 'work', "
            "ST_SetSRID(ST_MakePoint(-122.25, 37.5), 4326)::geography, 150) RETURNING id",
            (account_id(conn), name),
        )
        return (await cur.fetchone())[0]


async def _trip(state, place, started_at, category="unclassified", *, miles=2, end=None, account=None) -> int:
    async with state.pools[account or state.owner].connection() as conn:
        cur = await conn.execute(
            "INSERT INTO trips (account_id, device, source, started_at, ended_at, distance_m, category, "
            " start_place_id, end_place_id) VALUES (%s, 'manual', 'manual', %s, %s, %s, %s, %s, %s) RETURNING id",
            (account_id(conn), started_at, started_at + timedelta(minutes=30), miles * MILE, category, place, end),
        )
        return (await cur.fetchone())[0]


async def _value(state, sql, *params):
    async with state.pools[state.owner].connection() as conn:
        row = await (await conn.execute(sql, params)).fetchone()
        return row and row[0]


def _token(body: str) -> str:
    return re.search(r'hx-headers=\'\{"X-CSRF-Token": "([^"]*)"', body).group(1)


def _ids(body: str) -> list[int]:
    return [int(value) for value in re.findall(r'<article id="trip-(\d+)"', body)]


def _next_url(body: str) -> str | None:
    match = re.search(r'<div class="trip-pager">\s*<button[^>]*hx-get="([^"]+)"', body)
    return html.unescape(match.group(1)) if match else None


def _summary(body: str) -> str:
    """The page's reloaded region, as the summary route renders it."""
    region = body.split('<div id="place-year-summary">', 1)[1]
    return region.split('<div id="place-summary-status"', 1)[0].rsplit("</div>", 1)[0].strip()


def _badge(body: str) -> str | None:
    match = re.search(r'<span class="nav-badge" aria-hidden="true">(\d+)</span>', body)
    return match and match.group(1)


async def _page(state, place, **params):
    response = await state.client.get(f"/places/{place}", params={"year": YEAR, **params})
    assert response.status_code == 200, response.text
    return response.text


async def _act(state, place, path, **data):
    """A row action exactly as the place page sends it: its own token and URL."""
    response = await state.client.post(path, data=data, headers={
        "X-CSRF-Token": _token(await _page(state, place)), "HX-Request": "true",
        "HX-Current-URL": f"https://test/places/{place}?year={YEAR}",
    })
    assert response.status_code == 200, response.text
    return response


async def _assert_page_agrees(state, place):
    """The two small routes return what a full load renders."""
    body = await _page(state, place)
    summary = await state.client.get(f"/places/{place}/summary", params={"year": YEAR})
    assert summary.status_code == 200
    assert summary.text.strip() == _summary(body)
    count = await state.client.get("/review/count")
    assert count.status_code == 200 and count.headers["cache-control"] == "no-store, private"
    assert (str(count.json()["count"]) if count.json()["count"] else None) == _badge(body)
    return body


EDIT = {"category": "business", "purpose": "Visit", "notes": "", "vehicle_id": "", "date": "2025-03-04",
        "start_time": "09:00", "end_time": "09:30", "distance": "2.0", "exclusion": ""}


def test_every_row_action_works_with_the_token_the_place_page_rendered():
    async def check(state):
        place = await _place(state)
        kept = await _trip(state, place, _at(3, 4, 9))
        gone = await _trip(state, place, _at(3, 5, 9), end=place)

        tagged = await _act(state, place, f"/trips/{kept}/tag", category="personal")
        assert tagged.headers["x-archive-write"] == "success"
        assert _ids(tagged.text) == [kept]
        assert await _value(state, "SELECT category::text FROM trips WHERE id = %s", kept) == "personal"
        await _assert_page_agrees(state, place)

        edited = await _act(state, place, f"/trips/{kept}/edit", **EDIT)
        assert edited.headers["x-archive-write"] == "success"
        assert await _value(state, "SELECT purpose FROM trips WHERE id = %s", kept) == "Visit"

        acknowledged = await _act(state, place, f"/trips/{kept}/warnings/acknowledge")
        assert acknowledged.headers["x-archive-write"] == "success"

        await _act(state, place, f"/trips/{gone}/delete", fragment="true")
        assert await _value(state, "SELECT id FROM trips WHERE id = %s", gone) is None
        body = await _assert_page_agrees(state, place)
        assert _ids(body) == [kept]

        refused = await state.client.post(f"/trips/{kept}/tag", data={"category": "personal"},
                                          headers={"X-CSRF-Token": ""})
        assert refused.status_code == 403
    _run(check)


def _render_page_templates() -> tuple[int, set[str]]:
    """Every `render_page` call in the application, and the templates they
    name. Review chooses its template at run time."""
    calls, names = 0, set()
    for path in APP.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "render_page":
                calls += 1
                template = node.args[1]
                names.add(template.value if isinstance(template, ast.Constant) else "review.html")
    return calls, names


def test_every_page_renders_the_session_token():
    async def check(state):
        place = await _place(state)
        trip = await _trip(state, place, _at(3, 4, 9))
        templates = state.app.state.templates
        rendered, original = [], templates.TemplateResponse

        def recording(request, name, context, **kwargs):
            rendered.append(name)
            return original(request, name, context, **kwargs)
        templates.TemplateResponse = recording

        tokens = set()
        for path in ("/", "/calendar", "/stats", "/trips", f"/trips/{trip}", "/trips/manual", "/review",
                     "/expenses", "/places", f"/places/{place}", "/settings", "/settings/tracking",
                     "/settings/account"):
            response = await state.client.get(path)
            assert response.status_code == 200, path
            tokens.add(_token(response.text))
            assert _token(response.text), path
        assert len(tokens) == 1
        calls, names = _render_page_templates()
        assert calls and names <= set(rendered), names - set(rendered)
    _run(check)


def test_load_more_neither_repeats_nor_skips_a_trip():
    async def check(state):
        state.app.state.config = replace(state.app.state.config, trips_page_size=PAGE_SIZE)
        place, other = await _place(state), await _place(state, "Elsewhere")
        same = _at(6, 1, 12)
        # Oldest first. Four share a start time, across a page boundary.
        ids = [await _trip(state, place, _at(5, day, 9), end=place) for day in (1, 2)]
        ids += [await _trip(state, place, same) for _ in range(4)]
        ids += [await _trip(state, place, _at(6, 2, 9, 0, 0, 123456)),
                await _trip(state, other, _at(6, 2, 10), end=place)]
        await _trip(state, other, _at(6, 1, 12))
        await _trip(state, place, datetime(YEAR + 1, 1, 1, 0, 1, tzinfo=TZ))
        await _trip(state, place, datetime(YEAR - 1, 12, 31, 23, 59, tzinfo=TZ))
        newest_first = ids[::-1]

        body = await _page(state, place)
        assert _ids(body) == newest_first[:PAGE_SIZE]
        # Totals cover the year, not the page.
        assert "<span>Trips</span><strong>8</strong>" in body

        # Above the cursor: the cursor row itself goes, and a newer trip arrives.
        headers = {"X-CSRF-Token": _token(body)}
        gone = await state.client.post(f"/trips/{newest_first[2]}/delete", data={"fragment": "true"},
                                       headers=headers)
        assert gone.status_code == 200
        await _trip(state, place, _at(7, 1, 9))

        listed, url = [], _next_url(body)
        while url:
            page = await state.client.get(url)
            assert page.status_code == 200, page.text
            assert "<html" not in page.text
            assert len(_ids(page.text)) <= PAGE_SIZE
            listed += _ids(page.text)
            url = _next_url(page.text)
        assert listed == newest_first[PAGE_SIZE:]
    _run(check)


def test_a_full_last_page_offers_no_more():
    async def check(state):
        state.app.state.config = replace(state.app.state.config, trips_page_size=PAGE_SIZE)
        place = await _place(state)
        for day in range(1, PAGE_SIZE * 2 + 1):
            await _trip(state, place, _at(5, day, 9))
        body = await _page(state, place)
        page = await state.client.get(_next_url(body))
        assert len(_ids(page.text)) == PAGE_SIZE and _next_url(page.text) is None
    _run(check)


def test_the_fragments_refuse_junk_and_another_accounts_place():
    async def check(state):
        ours, theirs = await _place(state), await _place(state, "Theirs", OTHER)
        await _trip(state, theirs, _at(3, 4, 9), account=OTHER)
        cursor = {"year": YEAR, "before": f"{YEAR}-12-31T00:00:00+00:00", "before_id": 1}
        for path, params in ((f"/places/{theirs}/summary", {"year": YEAR}), (f"/places/{theirs}/trips", cursor)):
            assert (await state.client.get(path, params=params)).status_code == 404
        for junk in ({"before": ""}, {"before": f"{YEAR}-12-31T00:00:00"}, {"before_id": 0}, {"year": 9999}):
            response = await state.client.get(f"/places/{ours}/trips", params={**cursor, **junk})
            assert response.status_code == 422, junk
        for edge in ("0001-01-01T00:00:00+14:00", "9999-12-31T23:59:59-14:00"):
            response = await state.client.get(f"/places/{ours}/trips", params={**cursor, "before": edge})
            assert response.status_code == 200, edge
        assert (await state.client.get(f"/places/{ours}/summary")).status_code == 422
    _run(check)


def test_the_totals_fragment_matches_a_reload_when_the_year_gains_and_loses_its_report():
    async def check(state):
        place = await _place(state)
        body = await _assert_page_agrees(state, place)
        assert "place-report-heading" not in body
        trip = await _trip(state, place, _at(3, 4, 9))
        await _act(state, place, f"/trips/{trip}/tag", category="business")
        body = await _assert_page_agrees(state, place)
        assert "place-report-heading" in body and "<span>Business miles</span><strong>2.0 mi" in body
        await _act(state, place, f"/trips/{trip}/delete", fragment="true")
        body = await _assert_page_agrees(state, place)
        assert "place-report-heading" not in body and "<span>Trips</span><strong>0</strong>" in body
    _run(check)


def test_the_review_count_goes_from_one_to_none_and_back():
    async def check(state):
        place = await _place(state)
        trip = await _trip(state, place, _at(3, 4, 9))
        assert _badge(await _assert_page_agrees(state, place)) == "1"
        await _act(state, place, f"/trips/{trip}/tag", category="business")
        body = await _assert_page_agrees(state, place)
        assert _badge(body) is None and "remaining" not in body
        await _act(state, place, f"/trips/{trip}/tag", category="unclassified")
        assert _badge(await _assert_page_agrees(state, place)) == "1"
        # Another account's trips are not counted.
        await _trip(state, await _place(state, "Theirs", OTHER), _at(3, 4, 9), account=OTHER)
        assert (await state.client.get("/review/count")).json() == {"count": 1}
    _run(check)


def test_only_writes_that_can_change_the_review_count_mark_their_response():
    async def check(state):
        place = await _place(state)
        ids = [await _trip(state, place, _at(3, day, 9)) for day in range(1, 13)]
        headers = {"X-CSRF-Token": _token(await _page(state, place)), "HX-Request": "true"}
        archive = {**headers, "HX-Current-URL": "https://test/trips"}
        filtered = {**headers, "HX-Current-URL": "https://test/trips?category=unclassified"}
        on_place = {**headers, "HX-Current-URL": f"https://test/places/{place}"}
        week = {"dashboard_week": "2025-03-03"}
        edit = {**EDIT, "date": "2025-03-01"}

        async def marked(path, data, sent=headers):
            response = await state.client.post(path, data=data, headers=sent)
            assert response.status_code < 300, (path, data, response.text)
            return response.headers.get("x-review-count")

        async def expect(value, *writes):
            for write in writes:
                assert await marked(*write) == value, write

        first, second, third, fourth, *_ = ids
        await expect(
            "changed",
            (f"/trips/{first}/tag", {"category": "business"}, archive),
            (f"/trips/{first}/tag", {"category": "unclassified"}, archive),
            (f"/trips/{first}/tag", {"category": "business"}, filtered),
            (f"/trips/{first}/tag", {"category": "unclassified"}, on_place),
            (f"/trips/{first}/tag", {"category": "business", **week}),
            (f"/trips/{first}/tag", {"category": "unclassified", **week}),
            (f"/trips/{first}/edit", edit, on_place),
            (f"/review/{second}/tag", {"category": "business"}),
            (f"/review/{second}/undo", {"kind": "tag"}),
            (f"/review/{second}/tag", {"category": "business", "from": "2025-03-01", "place": str(place)}),
            (f"/review/{second}/delete", {}),
            (f"/trips/{third}/delete", {"fragment": "true"}, archive),
            (f"/trips/{fourth}/delete", {"fragment": "true"}, on_place),
            ("/trips/batch_update", {"trip_ids": ids[4:6], "category": "personal"}),
            ("/trips/batch_delete", {"trip_ids": ids[4:6]}),
        )
        await expect(
            None,
            (f"/trips/{first}/edit", {**edit, "purpose": "Other"}, on_place),
            (f"/trips/{first}/notes", {"notes": "n"}),
            (f"/trips/{first}/purpose", {"purpose": "p"}),
            (f"/trips/{first}/vehicle", {"vehicle_id": ""}),
            (f"/trips/{first}/exclusion", {"exclusion": "not_deductible"}),
            (f"/trips/{first}/warnings/acknowledge", {}, on_place),
            (f"/review/{ids[6]}/skip", {}),
            (f"/review/{ids[6]}/undo", {"kind": "skip"}),
            (f"/review/{ids[6]}/exclusion", {"exclusion": ""}),
            ("/trips/batch_update", {"trip_ids": ids[6:8], "set_purpose": "true", "purpose": "p"}),
            # These end in a full page load, which renders the count.
            (f"/trips/{ids[6]}/edit", {**edit, "date": "2025-03-07", **week}),
            (f"/trips/{ids[6]}/delete", week),
            (f"/trips/{ids[7]}/delete", {}),
        )
        # A redisplayed form saved nothing.
        invalid = await state.client.post(f"/trips/{ids[8]}/edit", headers=on_place,
                                          data={**edit, "distance": "nonsense"})
        assert invalid.status_code == 200
        assert "x-review-count" not in invalid.headers and "x-archive-write" not in invalid.headers
        refused = await state.client.post(f"/trips/{ids[1]}/tag", headers=headers, data={"category": "business"})
        assert refused.status_code == 404 and "x-review-count" not in refused.headers
    _run(check)
