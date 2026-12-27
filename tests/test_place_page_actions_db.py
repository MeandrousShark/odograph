"""The place page and the Review count through the real application: the
page's own token on every row action, keyset paging, the totals a row action
answers with, and which writes answer with the Review count."""
from __future__ import annotations

import ast
from dataclasses import replace
from datetime import datetime, timedelta
import html
import json
from pathlib import Path
import re
from zoneinfo import ZoneInfo

import pytest

from app.account_context import account_id
from app.capacity import CapacityBusy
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


OOB = ' hx-swap-oob="outerHTML"'


def _summary(body: str) -> str | None:
    """The place's totals, report and rules, in a page or in an answer."""
    match = re.search(r'<div id="place-year-summary".*?<section class="place-rules".*?</section>\s*</div>', body, re.S)
    return match and match.group(0)


def _badge(body: str) -> str | None:
    match = re.search(r'<span class="nav-badge" aria-hidden="true">(\d+)</span>', body)
    return match and match.group(1)


async def _page(state, place, **params):
    response = await state.client.get(f"/places/{place}", params={"year": YEAR, **params})
    assert response.status_code == 200, response.text
    return response.text


def _place_values(body: str) -> dict:
    """What the page's row list adds to every htmx request made inside it."""
    return json.loads(re.search(r"<div class=\"trip-archive-row-list\" hx-vals='([^']+)'>", body).group(1))


async def _act(state, place, path, *, status=200, values=None, **data):
    """A row action exactly as the place page sends it: its own token, URL
    and place values, or `values` in place of those."""
    body = await _page(state, place)
    response = await state.client.post(path, data={**data, **(_place_values(body) if values is None else values)}, headers={
        "X-CSRF-Token": _token(body), "HX-Request": "true",
        "HX-Current-URL": f"https://test/places/{place}?year={YEAR}",
    })
    assert response.status_code == status, response.text
    return response


async def _assert_answer_agrees(state, place, response, *, counted=True):
    """The answer carries the figures and the count a full load renders."""
    body = await _page(state, place)
    assert response.text.count(OOB) == 1
    assert _summary(response.text).replace(OOB, "") == _summary(body)
    assert response.headers.get("x-review-count") == ((_badge(body) or "0") if counted else None)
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
        await _assert_answer_agrees(state, place, tagged)

        edited = await _act(state, place, f"/trips/{kept}/edit", **EDIT)
        assert edited.headers["x-archive-write"] == "success"
        assert _ids(edited.text) == [kept]
        assert await _value(state, "SELECT purpose FROM trips WHERE id = %s", kept) == "Visit"
        await _assert_answer_agrees(state, place, edited)
        # The same category again leaves the count alone, but not the miles.
        edited = await _act(state, place, f"/trips/{kept}/edit", **{**EDIT, "distance": "7.0"})
        assert "7.0 mi" in _summary(edited.text)
        await _assert_answer_agrees(state, place, edited, counted=False)

        cleared = await _act(state, place, f"/trips/{kept}/tag", category="unclassified")
        await _assert_answer_agrees(state, place, cleared)

        acknowledged = await _act(state, place, f"/trips/{kept}/warnings/acknowledge")
        assert acknowledged.headers["x-archive-write"] == "success"
        assert _ids(acknowledged.text) == [kept] and _summary(acknowledged.text) is None

        deleted = await _act(state, place, f"/trips/{gone}/delete", fragment="true")
        assert await _value(state, "SELECT id FROM trips WHERE id = %s", gone) is None
        assert _ids(deleted.text) == []
        body = await _assert_answer_agrees(state, place, deleted)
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


def test_load_more_refuses_junk_and_another_accounts_place():
    async def check(state):
        ours, theirs = await _place(state), await _place(state, "Theirs", OTHER)
        await _trip(state, theirs, _at(3, 4, 9), account=OTHER)
        cursor = {"year": YEAR, "before": f"{YEAR}-12-31T00:00:00+00:00", "before_id": 1}
        assert (await state.client.get(f"/places/{theirs}/trips", params=cursor)).status_code == 404
        for junk in ({"before": ""}, {"before": f"{YEAR}-12-31T00:00:00"}, {"before_id": 0}, {"year": 9999}):
            response = await state.client.get(f"/places/{ours}/trips", params={**cursor, **junk})
            assert response.status_code == 422, junk
        for edge in ("0001-01-01T00:00:00+14:00", "9999-12-31T23:59:59-14:00"):
            response = await state.client.get(f"/places/{ours}/trips", params={**cursor, "before": edge})
            assert response.status_code == 200, edge
    _run(check)


def test_the_totals_follow_when_the_year_gains_and_loses_its_report():
    async def check(state):
        place = await _place(state)
        trip = await _trip(state, place, _at(3, 4, 9))
        tagged = await _act(state, place, f"/trips/{trip}/tag", category="business")
        body = await _assert_answer_agrees(state, place, tagged)
        assert "place-report-heading" in body and "<span>Business miles</span><strong>2.0 mi" in body
        deleted = await _act(state, place, f"/trips/{trip}/delete", fragment="true")
        body = await _assert_answer_agrees(state, place, deleted)
        assert "place-report-heading" not in body and "<span>Trips</span><strong>0</strong>" in body
    _run(check)


def test_the_answer_covers_the_year_on_the_page_not_the_trips_year():
    async def check(state):
        place = await _place(state)
        trip = await _trip(state, place, _at(3, 4, 9))
        await _trip(state, place, datetime(YEAR - 1, 6, 1, 9, tzinfo=TZ), miles=40)
        moved = await _act(state, place, f"/trips/{trip}/edit", **{**EDIT, "date": f"{YEAR - 1}-03-04"})
        assert f"Trips in {YEAR} that" in moved.text
        assert "<span>Trips</span><strong>0</strong>" in moved.text
        assert _summary(moved.text).replace(OOB, "") == _summary(await _page(state, place))
    _run(check)


def test_only_the_place_pages_values_bring_its_figures():
    async def check(state):
        ours, theirs = await _place(state), await _place(state, "Theirs", OTHER)
        kept = await _trip(state, ours, _at(3, 4, 9))
        ids = [await _trip(state, ours, _at(4, day, 9)) for day in range(1, 4)]
        absent = [{}] + [{"place_page": place, "place_page_year": YEAR} for place in (theirs, 10**30)]
        for gone, values in zip(ids, absent):
            for path, data in ((f"/trips/{kept}/tag", {"category": "personal"}),
                               (f"/trips/{kept}/tag", {"category": "unclassified"}),
                               (f"/trips/{kept}/edit", EDIT),
                               (f"/trips/{gone}/delete", {"fragment": "true"})):
                response = await _act(state, ours, path, values=values, **data)
                assert "place-year-summary" not in response.text
                assert "Theirs" not in response.text
                assert _ids(response.text) == ([] if "delete" in path else [kept])
                assert response.headers["x-archive-write"] == "success"
                assert response.headers["x-review-count"] == (_badge(await _page(state, ours)) or "0")
    _run(check)


@pytest.mark.parametrize("junk", [
    {"place_page": "x"}, {"place_page": "0"}, {"place_page": ""}, {"place_page_year": "x"},
    {"place_page_year": "0"}, {"place_page_year": "9999"}, {"place_page_year": ""},
    {"place_page": None}, {"place_page_year": None}, {"place_page": "", "place_page_year": ""},
])
def test_malformed_place_values_are_refused_before_anything_is_written(junk):
    async def check(state):
        place = await _place(state)
        trip = await _trip(state, place, _at(3, 4, 9))
        values = {key: value for key, value in
                  {"place_page": place, "place_page_year": YEAR, **junk}.items() if value is not None}
        before = await _value(state, "SELECT trips::text FROM trips WHERE id = %s", trip)
        for path, data in ((f"/trips/{trip}/tag", {"category": "personal"}), (f"/trips/{trip}/edit", EDIT),
                           (f"/trips/{trip}/delete", {"fragment": "true"})):
            await _act(state, place, path, status=422, values=values, **data)
        assert await _value(state, "SELECT trips::text FROM trips WHERE id = %s", trip) == before
    _run(check)


def test_no_swapped_in_markup_hides_the_pages_values_from_its_rows():
    """htmx gives a request the values of every element around it, the
    nearest winning. The row list holds them, so what is swapped inside it
    must not set or stop them."""
    async def check(state):
        state.app.state.config = replace(state.app.state.config, trips_page_size=PAGE_SIZE)
        place = await _place(state)
        ids = [await _trip(state, place, _at(5, day, 9)) for day in range(1, PAGE_SIZE + 3)]
        body = await _page(state, place)
        assert _place_values(body) == {"place_page": place, "place_page_year": YEAR}
        rows = body.split('<div class="trip-archive-row-list"', 1)[1]
        assert _ids(rows) == _ids(body) and _next_url(rows)

        inside = [rows.split(">", 1)[1], (await state.client.get(_next_url(body))).text]
        for path in (f"/trips/{ids[-1]}/edit", f"/trips/{ids[-1]}/card"):
            inside.append((await state.client.get(path, params=_place_values(body))).text)
        redisplayed = await _act(state, place, f"/trips/{ids[-1]}/edit", **{**EDIT, "distance": "nonsense"})
        tagged = await _act(state, place, f"/trips/{ids[-1]}/tag", category="business")
        for text in (*inside, redisplayed.text, tagged.text):
            assert _ids(text)
            assert "place_page" not in text and "hx-disinherit" not in text
        assert _summary(redisplayed.text) is None
        assert "trip-edit-card" in redisplayed.text
    _run(check)


def test_a_failed_read_after_the_commit_still_reports_the_write(monkeypatch):
    async def check(state):
        place = await _place(state)
        trip = await _trip(state, place, _at(3, 4, 9))
        raised = []

        async def fail(*args):
            raised.append(args)
            raise error
        monkeypatch.setattr("app.ui.places._fetch_place_year", fail)
        # The page itself reads the same figures, so send its values by hand.
        headers = {"X-CSRF-Token": _token((await state.client.get("/review")).text), "HX-Request": "true"}
        values = {"place_page": place, "place_page_year": YEAR}

        async def act(path, **data):
            return await state.client.post(path, data={**values, **data}, headers=headers)

        error = RuntimeError("synthetic")
        tagged = await act(f"/trips/{trip}/tag", category="business")
        assert tagged.status_code == 200 and _ids(tagged.text) == [trip]
        assert _summary(tagged.text) is None and tagged.headers["x-review-count"] == "0"
        edited = await act(f"/trips/{trip}/edit", **{**EDIT, "category": "unclassified"})
        assert edited.status_code == 200 and _ids(edited.text) == [trip]
        assert edited.headers["x-review-count"] == "1"

        error = CapacityBusy("synthetic")
        for path, data in ((f"/trips/{trip}/tag", {"category": "personal"}), (f"/trips/{trip}/edit", EDIT),
                           (f"/trips/{trip}/delete", {"fragment": "true"})):
            busy = await act(path, **data)
            assert busy.status_code == 204 and busy.headers["hx-refresh"] == "true", path
        assert await _value(state, "SELECT id FROM trips WHERE id = %s", trip) is None
        assert len(raised) == 5
    _run(check)


def test_only_writes_that_can_change_the_review_count_answer_with_it():
    async def check(state):
        place = await _place(state)
        ids = [await _trip(state, place, _at(3, day, 9)) for day in range(1, 13)]
        headers = {"X-CSRF-Token": _token(await _page(state, place)), "HX-Request": "true"}
        archive = {**headers, "HX-Current-URL": "https://test/trips"}
        filtered = {**headers, "HX-Current-URL": "https://test/trips?category=unclassified"}
        on_place = {**headers, "HX-Current-URL": f"https://test/places/{place}"}
        week = {"dashboard_week": "2025-03-03"}
        edit = {**EDIT, "date": "2025-03-01"}

        async def stored():
            return await _value(state, "SELECT count(*) FROM trips WHERE account_id = %s AND category = 'unclassified'",
                                state.owner)

        async def answered(path, data, sent=headers):
            response = await state.client.post(path, data=data, headers=sent)
            assert response.status_code < 300, (path, data, response.text)
            return response.headers.get("x-review-count")

        first, second, third, fourth, *_ = ids
        # Another account's trips are not counted.
        await _trip(state, await _place(state, "Theirs", OTHER), _at(3, 4, 9), account=OTHER)
        for write in (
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
            (f"/review/{second}/undo", {"kind": "tag"}),
            (f"/review/{second}/delete", {}),
            (f"/trips/{third}/delete", {"fragment": "true"}, archive),
            (f"/trips/{fourth}/delete", {"fragment": "true"}, on_place),
            ("/trips/batch_update", {"trip_ids": ids[4:6], "category": "personal"}),
            ("/trips/batch_delete", {"trip_ids": ids[9:11]}),
        ):
            before = await stored()
            assert await answered(*write) == str(await stored()), write
            assert await stored() != before, write
        for write in (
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
        ):
            assert await answered(*write) is None, write
        # A redisplayed form saved nothing.
        invalid = await state.client.post(f"/trips/{ids[8]}/edit", headers=on_place,
                                          data={**edit, "distance": "nonsense"})
        assert invalid.status_code == 200
        assert "x-review-count" not in invalid.headers and "x-archive-write" not in invalid.headers
        refused = await state.client.post(f"/trips/{ids[1]}/tag", headers=headers, data={"category": "business"})
        assert refused.status_code == 404 and "x-review-count" not in refused.headers
    _run(check)


def test_the_count_goes_to_none_and_back_in_every_kind_of_answer():
    async def check(state):
        place = await _place(state)
        trip = await _trip(state, place, _at(3, 4, 9))
        headers = {"X-CSRF-Token": _token(await _page(state, place)), "HX-Request": "true"}
        archive = {**headers, "HX-Current-URL": "https://test/trips"}
        filtered = {**headers, "HX-Current-URL": "https://test/trips?category=unclassified"}
        week = {"dashboard_week": "2025-03-03"}
        for out, back in (
            *(((f"/trips/{trip}/tag", {"category": "business", **extra}, sent),
               (f"/trips/{trip}/tag", {"category": "unclassified", **extra}, sent))
              for sent, extra in ((headers, {}), (archive, {}), (filtered, {}), (headers, week))),
            ((f"/trips/{trip}/edit", EDIT, headers),
             (f"/trips/{trip}/edit", {**EDIT, "category": "unclassified"}, headers)),
            ((f"/review/{trip}/tag", {"category": "business"}, headers),
             (f"/review/{trip}/undo", {"kind": "tag"}, headers)),
            (("/trips/batch_update", {"trip_ids": [trip], "category": "business"}, headers),
             ("/trips/batch_update", {"trip_ids": [trip], "category": "unclassified"}, headers)),
        ):
            for (path, data, sent), count in ((out, "0"), (back, "1")):
                response = await state.client.post(path, data=data, headers=sent)
                assert response.headers.get("x-review-count") == count, (path, data, response.text)
                assert (_badge(await _page(state, place)) or "0") == count
    _run(check)


async def _fail_review_count(*args):
    raise CapacityBusy("synthetic")


def test_a_failed_count_undoes_the_writes_that_read_it_before_the_commit(monkeypatch):
    """Review and the bulk actions cannot act on an answer that says saved
    but reload, so for them a count that cannot be read must save nothing."""
    async def check(state):
        place = await _place(state)
        trip = await _trip(state, place, _at(3, 4, 9))
        tagged = await _trip(state, place, _at(3, 5, 9), "business")
        headers = {"X-CSRF-Token": _token(await _page(state, place)), "HX-Request": "true"}

        async def stored():
            return await _value(state, "SELECT array_agg(trips::text ORDER BY id) FROM trips WHERE account_id = %s",
                                state.owner)
        before = await stored()
        writes = (
            (f"/review/{trip}/tag", {"category": "business"}),
            (f"/review/{tagged}/undo", {"kind": "tag"}),
            (f"/review/{trip}/delete", {}),
            ("/trips/batch_update", {"trip_ids": [trip, tagged], "category": "personal"}),
            ("/trips/batch_delete", {"trip_ids": [trip, tagged]}),
        )
        with monkeypatch.context() as patch:
            patch.setattr("app.ui.review._fetch_review_count", _fail_review_count)
            patch.setattr("app.ui.trips._fetch_review_count", _fail_review_count)
            for path, data in writes:
                response = await state.client.post(path, data=data, headers=headers)
                assert response.status_code == 503, (path, response.text)
                assert "x-review-count" not in response.headers and "hx-refresh" not in response.headers
                assert await stored() == before, path
        # The same requests do write once the count can be read.
        for path, data in writes[:2]:
            assert (await state.client.post(path, data=data, headers=headers)).status_code == 200
            assert await stored() != before
    _run(check)


def test_a_dashboard_tag_is_saved_when_the_count_after_it_fails(monkeypatch):
    async def check(state):
        place = await _place(state)
        trip = await _trip(state, place, _at(3, 4, 9))
        headers = {"X-CSRF-Token": _token(await _page(state, place)), "HX-Request": "true"}
        monkeypatch.setattr("app.ui.trips._fetch_review_count", _fail_review_count)
        response = await state.client.post(f"/trips/{trip}/tag", headers=headers, data={
            "category": "business", "dashboard_week": "2025-03-03"})
        # Saved, and the reload renders the count.
        assert response.status_code == 204 and response.headers["hx-refresh"] == "true"
        assert await _value(state, "SELECT category::text FROM trips WHERE id = %s", trip) == "business"
    _run(check)
