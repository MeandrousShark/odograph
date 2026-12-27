from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from io import BytesIO
import itertools
import math
import time
from zoneinfo import ZoneInfo

import pytest
from openpyxl import load_workbook

from app.expenses import OdometerSpan, build_expense_report, comparison_caveat_lines, odometer_span, provisional_reason
from app.export import to_report_xlsx, to_range_report_xlsx
from app.odometer import OdometerReading, vehicle_coverage_for_report
from app.preparation_resources import SpoolReservation, ResourceBudget
from app.preparation_sort import SortedRecords
from app.rates import YearRate
from app.report import build_annual_report, build_range_report
from app.report_renderer import Renderer, Replay

pytestmark = pytest.mark.unit
TZ = ZoneInfo('America/New_York')
RATES = {2026: YearRate(.7, .8, 7)}
NAMES = {2: 'Straße', 10: 'STRASSE', 20: '車', 101: '車'}


def trip(i, vid):
    stamp = datetime(2026, 1, 1, tzinfo=TZ) + timedelta(hours=i * 7)
    return dict(id=i, vehicle_id=vid, vehicle_name=NAMES[vid], started_at=stamp,
                ended_at=stamp + timedelta(minutes=12), display_distance_m=[1e16, 1.0, 2.0, 1e-5][i % 4],
                category=['business', 'personal', 'unclassified'][i % 3], exclusion=None,
                purpose='work' if i % 2 else '', purpose_nonblank=bool(i % 2), notes='a<&',
                has_gap=bool(i % 3), snap_status='low_confidence', source='manual',
                start_lat=2.0, start_lon=3.0, end_lat=2.1, end_lon=3.1)


def text(renderer, key, value):
    class Channel:
        def recv_text(self): return value.encode()
    renderer.text(key, len(value.encode()), Channel())


def populated(tmp_path, rows, expenses, readings, kind='annual_xlsx'):
    reservation = SpoolReservation.acquire(tmp_path / 'spool', time.monotonic() + 5)
    renderer = Renderer(ResourceBudget(reservation.directory))
    text(renderer, 'display_tz', str(TZ))
    text(renderer, 'email', 'ß A<&@example.com')
    text(renderer, 'app_version', 'test')
    renderer.initialize(dict(kind=kind, start='2026-01-01', end='2026-12-31', user=dict(id=1,is_admin=True,has_avatar=False,avatar_version=0), csrf='csrf', csp_nonce='nonce', review_count=1, storage=None, request_path='/report/2026'))
    text(renderer, 'rate1', '.7'); text(renderer, 'rate2', '.8')
    renderer.rate(dict(year=2026, has_rate2=True, h2_start_month=7))
    for row in rows: renderer.global_fold.add(row)
    for vid in NAMES:
        text(renderer, 'vehicle_name', NAMES[vid]); renderer.begin_group(vid)
        for row in rows:
            if row['vehicle_id'] == vid: renderer.group_trip(row)
        for row in expenses:
            if row['vehicle_id'] == vid: renderer.group_expense(row)
        for row in readings:
            if row['vehicle_id'] == vid: renderer.reading(row)
        renderer.end_group()
    for row in rows: renderer.detail_row(renderer.serial(row))
    for row in expenses: renderer.expense_row(renderer.serial(row))
    return renderer, reservation


def normalize(raw):
    wb = load_workbook(BytesIO(raw))
    return [(ws.title, [(tuple((c.value, c.data_type, c.number_format, str(c.font)) for c in row)) for row in ws],
             {name: dim.width for name, dim in ws.column_dimensions.items()}) for ws in wb]


def coverage(rows, readings):
    byread = {(vid, NAMES[vid]): [OdometerReading(r['recorded_at'], r['odometer_m']) for r in readings if r['vehicle_id'] == vid] for vid in NAMES}
    bytrip = {(vid, NAMES[vid]): [(r['started_at'], r['display_distance_m']) for r in rows if r['vehicle_id'] == vid] for vid in NAMES}
    return vehicle_coverage_for_report(byread, bytrip, datetime(2026,1,1,tzinfo=TZ), datetime(2027,1,1,tzinfo=TZ))


def test_complete_multivehicle_workbook(tmp_path):
    rows = [trip(i, list(NAMES)[i % 4]) for i in range(1025)]
    expenses = [dict(id=i, vehicle_id=vid, vehicle_name=NAMES[vid], incurred_on=date(2026,1,1), amount=Decimal('12.34') + i, category='fuel', treatment='business_use_allocated', notes='<&') for i,vid in enumerate(NAMES,1)]
    readings = [dict(vehicle_id=vid, vehicle_name=NAMES[vid], recorded_at=stamp, odometer_m=meters) for vid in NAMES for stamp,meters in ((datetime(2026,1,1,tzinfo=TZ),0.0),(datetime(2026,7,1,tzinfo=TZ),1e19),(datetime(2027,1,1,tzinfo=TZ),2e19))]
    renderer, reservation = populated(tmp_path, rows, expenses, readings)
    try:
        result = renderer.render()
        actual = renderer.budget.path(result['path']).read_bytes()
        expected = to_report_xlsx(build_annual_report(rows,RATES,TZ,2026),rows,RATES,TZ,coverage(rows,readings),build_expense_report(2026,rows,expenses,readings,RATES,TZ),expenses)
        assert normalize(actual) == normalize(expected)
        renderer.budget.verify('report.xlsx')
        assert not list(reservation.directory.glob('report-sheet-*'))
    finally:
        renderer.close(); reservation.release()


@pytest.mark.parametrize('reverse_treatments',[False,True])
def test_decimal_global_first_seen_orders(tmp_path,reverse_treatments):
    for permutation in itertools.permutations(NAMES):
        rows = [trip(i, vid) for i,vid in enumerate(NAMES)]
        amounts = dict(zip(NAMES, map(Decimal, ['1E25','.001','-1E25','.004'])))
        treatments = ('fully_business','business_use_allocated') if reverse_treatments else ('business_use_allocated','fully_business')
        expenses = [dict(id=i,vehicle_id=vid,vehicle_name=NAMES[vid],incurred_on=date(2026,1,1),amount=amounts[vid],category='fuel',treatment=treatment) for i,(treatment,vid) in enumerate(itertools.product(treatments,permutation),1)]
        renderer,reservation = populated(tmp_path,rows,expenses,[])
        try:
            expected = build_expense_report(2026,rows,expenses,[],RATES,TZ)
            renderer.comparisons.finish(); renderer.allocated_ranks.finish(); renderer.fully_ranks.finish()
            assert list(Replay(renderer.comparisons,renderer._comparison)) == expected.comparisons
            from app.expenses import _money
            assert _money(sum((Decimal(r['amount']) for r in renderer.allocated_ranks),Decimal('0'))) == expected.allocated_total
            assert _money(sum((Decimal(r['amount']) for r in renderer.fully_ranks),Decimal('0'))) == expected.fully_business_total
        finally: renderer.close(); reservation.release()


def test_external_sort_long_unicode_keys_and_secondary(tmp_path):
    reservation = SpoolReservation.acquire(tmp_path/'spool',time.monotonic()+5)
    budget = ResourceBudget(reservation.directory)
    try:
        for numeric in (False,True):
            sorter = SortedRecords(budget,'numeric' if numeric else 'strings',numeric=numeric)
            values = [(('ß' * 40000 + str(i % 3)).casefold(), i) for i in range(1025)]
            for key,i in reversed(values):
                raw = key.encode(); sorter.append((raw[j:j+65520] for j in range(0,len(raw),65520)), i, {'id':i})
            assert [r['id'] for r in sorter] == [i for key,i in sorted(values,key=lambda x:(x[0],x[1] if numeric else str(x[1])))]
            sorter.close()
    finally: reservation.release()


@pytest.mark.parametrize('kind', ['annual_html', 'range_html'])
def test_complete_html_literal_token_names_and_avatar(tmp_path, kind, monkeypatch):
    from types import SimpleNamespace
    from app.main import make_templates
    from app.report import next_year_disabled
    # Literal token-like source text is escaped and replayed once, never parsed recursively.
    name = ('<&\" ß\u2003車__ODOGRAPH_TEXT_0000000000000000_0000000000000003__' * 2000)
    monkeypatch.setitem(NAMES, 2, name)
    rows = [trip(1, 2)]
    renderer,reservation = populated(tmp_path,rows,[],[],kind)
    email = 'ß A<&@example.com'
    csrf = '__ODOGRAPH_TEXT_0000000000000000_0000000000000003__<&車' * 1500
    text(renderer,'csrf',csrf)
    text(renderer,'csp_nonce','nonce<&')
    try:
        result = renderer.render()
        report = build_annual_report(rows,RATES,TZ,2026) if kind.startswith('annual') else build_range_report(rows,RATES,TZ,date(2026,1,1),date(2026,12,31))
        templates = make_templates(SimpleNamespace(display_tz=TZ,app_version='test'))
        metadata = renderer.metadata
        user = {**metadata['user'],'email':email,'name':email.split('@',1)[0]}
        expected = templates.env.get_template('report.html' if kind.startswith('annual') else 'report_range.html').render(
            report=report,odometer_coverage=[],expense_report=build_expense_report(2026,rows,[],[],RATES,TZ),user=user,
            csrf=csrf,csp_nonce='nonce<&',review_count=1,storage=None,
            next_year_disabled=next_year_disabled(2026,datetime.now(TZ)),request=SimpleNamespace(url=SimpleNamespace(path='/report/2026')))
        assert renderer.budget.path(result['path']).read_text() == expected
    finally: renderer.close(); reservation.release()


@pytest.mark.parametrize(('demo_mode','shown'),[(True,True),(False,False)])
def test_report_page_carries_the_demo_banner_only_in_demo_mode(tmp_path, demo_mode, shown):
    # The helper process has an empty environment and its own templates.
    renderer,reservation = populated(tmp_path,[trip(1,2)],[],[],'annual_html')
    text(renderer,'csp_nonce','nonce')
    renderer.metadata = {**renderer.metadata,'demo_mode':demo_mode}
    try:
        body = renderer.budget.path(renderer.render()['path']).read_text()
        assert ('class="demo-banner"' in body) is shown
    finally: renderer.close(); reservation.release()


def test_range_workbook_and_existing_prefix_illegal_character_order(tmp_path, monkeypatch):
    name = '車' * 32767 + '\x01remaining'
    monkeypatch.setitem(NAMES, 2, name)
    rows = [trip(1,2)]
    rows[0]['notes'] = 'n' * 32767 + '\x01'
    renderer,reservation = populated(tmp_path,rows,[],[],'range_xlsx')
    try:
        result = renderer.render()
        expected = to_range_report_xlsx(build_range_report(rows,RATES,TZ,date(2026,1,1),date(2026,12,31)),rows,RATES,TZ)
        assert normalize(renderer.budget.path(result['path']).read_bytes()) == normalize(expected)
    finally: renderer.close(); reservation.release()


def test_workbook_exhaustion_retains_no_unfinished_xml(tmp_path, monkeypatch):
    from app.preparation_resources import PreparationResourceError
    rows = [trip(i,2) for i in range(100)]
    renderer,reservation = populated(tmp_path,rows,[],[])
    # Enough for the existing inputs; insufficient for complete XML plus ZIP.
    monkeypatch.setattr('app.preparation_resources.OPERATION_BYTES',renderer.budget.usage()[0]+32768)
    try:
        with pytest.raises(PreparationResourceError): renderer.render()
        assert not list(reservation.directory.glob('report-sheet-*'))
    finally: renderer.close();reservation.release()


def test_illegal_character_inside_xlsx_prefix_still_fails_and_cleans(tmp_path):
    from openpyxl.utils.exceptions import IllegalCharacterError
    rows = [trip(1,2)]
    rows[0]['notes'] = '\x01not outside prefix'
    renderer,reservation = populated(tmp_path,rows,[],[])
    try:
        with pytest.raises(IllegalCharacterError): renderer.render()
        assert not list(reservation.directory.glob('report-sheet-*'))
    finally: renderer.close();reservation.release()


@pytest.mark.parametrize('kind', ['annual_html', 'range_html'])
@pytest.mark.parametrize('display_name', ['Ada @ Work <x>', 'ops@home', '山田 太郎', 'Cher', ''])
def test_html_header_uses_display_name_without_email_split(tmp_path, kind, display_name):
    from types import SimpleNamespace
    from app.main import make_templates
    from app.report import next_year_disabled
    rows = [trip(1, 2)]
    renderer,reservation = populated(tmp_path,rows,[],[],kind)
    email = 'ß A<&@example.com'
    text(renderer,'display_name',display_name)
    text(renderer,'csrf','csrf')
    text(renderer,'csp_nonce','nonce')
    try:
        result = renderer.render()
        assert 'display_name' not in renderer.metadata['user']
        report = build_annual_report(rows,RATES,TZ,2026) if kind.startswith('annual') else build_range_report(rows,RATES,TZ,date(2026,1,1),date(2026,12,31))
        templates = make_templates(SimpleNamespace(display_tz=TZ,app_version='test'))
        user = {**renderer.metadata['user'],'email':email,'name':display_name or email.split('@',1)[0]}
        if display_name:
            user['display_name'] = display_name
        expected = templates.env.get_template('report.html' if kind.startswith('annual') else 'report_range.html').render(
            report=report,odometer_coverage=[],expense_report=build_expense_report(2026,rows,[],[],RATES,TZ),user=user,
            csrf='csrf',csp_nonce='nonce',review_count=1,storage=None,
            next_year_disabled=next_year_disabled(2026,datetime.now(TZ)),request=SimpleNamespace(url=SimpleNamespace(path='/report/2026')))
        actual = renderer.budget.path(result['path']).read_text()
        assert actual == expected
        if display_name:
            assert display_name.split()[0][0].upper() in actual.split('class="account-avatar" aria-hidden="true">', 1)[1][:16]
    finally: renderer.close(); reservation.release()


@pytest.mark.parametrize('kind', ['annual_xlsx', 'range_xlsx'])
def test_carried_year_parity_from_a_single_earlier_rate_row(tmp_path, kind):
    # A 2027 report priced from the one 2026 rate row the helper receives:
    # both folds must set the carried caveat, or the Summary sheets differ.
    rows = [{**trip(i, 2), 'started_at': trip(i, 2)['started_at'].replace(year=2027),
             'ended_at': trip(i, 2)['ended_at'].replace(year=2027)} for i in range(12)]
    reservation = SpoolReservation.acquire(tmp_path / 'spool', time.monotonic() + 5)
    renderer = Renderer(ResourceBudget(reservation.directory))
    try:
        text(renderer, 'display_tz', str(TZ))
        text(renderer, 'email', 'a@example.com')
        text(renderer, 'app_version', 'test')
        renderer.initialize(dict(kind=kind, start='2027-01-01', end='2027-12-31', user=dict(id=1,is_admin=True,has_avatar=False,avatar_version=0), csrf='csrf', csp_nonce='nonce', review_count=1, storage=None, request_path='/report/2027'))
        text(renderer, 'rate1', '.7'); text(renderer, 'rate2', '.8')
        renderer.rate(dict(year=2026, has_rate2=True, h2_start_month=7))
        for row in rows: renderer.global_fold.add(row)
        text(renderer, 'vehicle_name', NAMES[2]); renderer.begin_group(2)
        for row in rows: renderer.group_trip(row)
        renderer.end_group()
        for row in rows: renderer.detail_row(renderer.serial(row))
        helper = renderer.global_fold.report(renderer.rates, [], kind.startswith('annual'))
        assert helper.caveats.carried_from_year == 2026
        assert helper.caveats.carried_rate_per_mi == .8
        reference = build_range_report(rows, RATES, TZ, date(2027,1,1), date(2027,12,31))
        assert helper.caveats == reference.caveats
        result = renderer.render()
        if kind.startswith('annual'):
            expected = to_report_xlsx(build_annual_report(rows,RATES,TZ,2027),rows,RATES,TZ,[],build_expense_report(2027,rows,[],[],RATES,TZ),[])
        else:
            expected = to_range_report_xlsx(reference,rows,RATES,TZ)
        actual = normalize(renderer.budget.path(result['path']).read_bytes())
        assert actual == normalize(expected)
        summary = [cell[0] for row in actual[0][1] for cell in row]
        assert ("No 2027 mileage rate is saved. 2027 figures use the 2026 rate of "
                "$0.8000/mi until you add one.") in summary
    finally:
        renderer.close(); reservation.release()


MI = 1609.344


def _counted(when, miles=10.0, category='business', exclusion=None, vid=2):
    return dict(id=int(when.timestamp()), vehicle_id=vid, vehicle_name=NAMES[vid], started_at=when,
                display_distance_m=miles * MI, category=category, exclusion=exclusion,
                purpose_nonblank=True, has_gap=False, snap_status='ok', source='detected')


def _odo(when, miles, vid=2):
    return dict(vehicle_id=vid, vehicle_name=NAMES[vid], recorded_at=when, odometer_m=miles * MI)


def _both(tmp_path, rows, expenses, readings, tz=TZ):
    """One vehicle's comparison from build_expense_report and the streamed fold."""
    # The projection's order: trips, expenses, then readings, each sorted.
    rows = sorted(rows, key=lambda r: r['started_at'])
    readings = sorted(readings, key=lambda r: r['recorded_at'])
    reservation = SpoolReservation.acquire(tmp_path / 'spool', time.monotonic() + 5)
    renderer = Renderer(ResourceBudget(reservation.directory))
    try:
        text(renderer, 'display_tz', str(tz))
        text(renderer, 'email', 'a@example.com')
        text(renderer, 'app_version', 'test')
        renderer.initialize(dict(kind='annual_xlsx', start='2026-01-01', end='2026-12-31', user=dict(id=1,is_admin=True,has_avatar=False,avatar_version=0), csrf='csrf', csp_nonce='nonce', review_count=1, storage=None, request_path='/report/2026'))
        text(renderer, 'rate1', '.7'); text(renderer, 'rate2', '.8')
        renderer.rate(dict(year=2026, has_rate2=True, h2_start_month=7))
        text(renderer, 'vehicle_name', NAMES[2]); renderer.begin_group(2)
        for row in rows: renderer.group_trip(row)
        for row in expenses: renderer.group_expense(row)
        for row in readings: renderer.reading(row)
        renderer.end_group()
        renderer.comparisons.finish()
        streamed = list(Replay(renderer.comparisons, renderer._comparison))
    finally:
        renderer.close(); reservation.release()
    expected = build_expense_report(2026, rows, expenses, readings, RATES, tz).comparisons
    assert streamed == expected
    assert len(expected) == 1
    return expected[0]


def _local(*parts, tz=TZ):
    return datetime(*parts, tzinfo=tz)


def _year_trips(start_month=1, end_month=12):
    return [_counted(_local(2026, m, 15, 12), 100, 'business' if m % 2 else 'personal')
            for m in range(start_month, end_month + 1)]


def _interpolate(boundary, before, after):
    elapsed = Decimal((after[0] - before[0]) // timedelta(microseconds=1))
    offset = Decimal((boundary - before[0]) // timedelta(microseconds=1))
    return Decimal(before[1]) + (Decimal(after[1]) - Decimal(before[1])) * offset / elapsed


def _odometer_backed(line, miles, interpolated):
    assert line.denominator_source == 'odometer'
    assert line.provisional is False and line.invalid_odometer is False
    assert line.interpolated is interpolated
    assert Decimal(str(line.denominator_m)) == pytest.approx(Decimal(str(miles)) * Decimal(str(MI)))


def _provisional(line, invalid=False):
    assert line.denominator_source == 'gps'
    assert line.provisional is True
    assert line.invalid_odometer is invalid
    assert line.interpolated is False


def test_anchor_reading_on_the_boundary(tmp_path):
    readings = [_odo(_local(2026, 1, 1), 1000), _odo(_local(2026, 7, 1), 6000), _odo(_local(2027, 1, 1), 13000)]
    line = _both(tmp_path, _year_trips(), [], readings)
    _odometer_backed(line, 12000, False)
    assert not any('estimates the reading' in c for c in comparison_caveat_lines([line]))


def test_anchor_readings_two_days_late_at_both_ends_interpolate(tmp_path):
    points = [(_local(2025, 10, 1), 0), (_local(2026, 1, 3), 3000), (_local(2026, 10, 1), 9000), (_local(2027, 1, 3), 12000)]
    line = _both(tmp_path, _year_trips(), [], [_odo(when, miles) for when, miles in points])
    start = _interpolate(_local(2026, 1, 1), points[0], points[1])
    end = _interpolate(_local(2027, 1, 1), points[2], points[3])
    assert Decimal(3000) - start < 70 and Decimal(12000) - end < 70
    _odometer_backed(line, end - start, True)
    assert ("An Odometer-backed share estimates the reading at January 1 from the readings around it, "
            "or starts or ends at a vehicle's first or last reading when it was not driven before or after.") in comparison_caveat_lines([line])


def test_anchor_nearer_reading_forty_days_out_is_provisional(tmp_path):
    readings = [_odo(_local(2025, 11, 22), 0), _odo(_local(2026, 2, 10), 2000), _odo(_local(2027, 1, 1), 13000)]
    _provisional(_both(tmp_path, _year_trips(), [], readings))


def test_anchor_equal_readings_inside_span_are_valid(tmp_path):
    readings = [_odo(_local(2026, 1, 1), 1000), _odo(_local(2026, 6, 1), 5000), _odo(_local(2026, 7, 1), 5000), _odo(_local(2027, 1, 1), 9000)]
    _odometer_backed(_both(tmp_path, _year_trips(), [], readings), 8000, False)


def test_anchor_equal_readings_across_a_boundary_are_valid(tmp_path):
    readings = [_odo(_local(2025, 12, 20), 1000), _odo(_local(2026, 1, 10), 1000), _odo(_local(2027, 1, 1), 9000)]
    _odometer_backed(_both(tmp_path, _year_trips(), [], readings), 8000, True)


def test_anchor_rollback_inside_span_is_invalid(tmp_path):
    readings = [_odo(_local(2026, 1, 1), 1000), _odo(_local(2026, 6, 1), 900), _odo(_local(2027, 1, 1), 9000)]
    _provisional(_both(tmp_path, _year_trips(), [], readings), invalid=True)


def test_anchor_rollback_between_readings_around_a_boundary_is_invalid(tmp_path):
    readings = [_odo(_local(2025, 12, 20), 1000), _odo(_local(2026, 1, 10), 900), _odo(_local(2027, 1, 1), 9000)]
    _provisional(_both(tmp_path, _year_trips(), [], readings), invalid=True)


def test_anchor_rollbacks_outside_the_used_readings_are_ignored(tmp_path):
    readings = [_odo(_local(2025, 6, 1), 5000), _odo(_local(2026, 1, 1), 1000), _odo(_local(2027, 1, 1), 9000), _odo(_local(2027, 3, 1), 100)]
    _odometer_backed(_both(tmp_path, _year_trips(), [], readings), 8000, False)


@pytest.mark.parametrize(('earlier', 'anchored'), [
    (None, True),
    (_counted(_local(2026, 5, 1, 12)), False),
    (_counted(_local(2026, 5, 1, 12), exclusion='not_my_vehicle'), True),
])
def test_anchor_vehicle_bought_in_june(tmp_path, earlier, anchored):
    rows = _year_trips(7) + ([earlier] if earlier else [])
    readings = [_odo(_local(2026, 6, 1), 10), _odo(_local(2027, 1, 1), 5010)]
    line = _both(tmp_path, rows, [], readings)
    if anchored:
        _odometer_backed(line, 5000, True)
    else:
        _provisional(line)


def test_anchor_vehicle_sold_in_september_ends_at_its_last_reading(tmp_path):
    readings = [_odo(_local(2026, 1, 1), 1000), _odo(_local(2026, 9, 1), 6000)]
    _odometer_backed(_both(tmp_path, _year_trips(1, 8), [], readings), 5000, True)


@pytest.mark.parametrize('with_trips', [True, False])
def test_anchor_one_reading_in_the_year_is_provisional(tmp_path, with_trips):
    rows = _year_trips() if with_trips else []
    expenses = [] if with_trips else [_expense_row(1, 'fuel', '40.00', 'business_use_allocated')]
    line = _both(tmp_path, rows, expenses, [_odo(_local(2026, 6, 1), 5000)])
    _provisional(line)
    assert not any('inconsistent full-year odometer span' in c for c in comparison_caveat_lines([line]))


def test_anchor_boundary_is_local_midnight_in_a_non_utc_zone(tmp_path):
    zone = ZoneInfo('Pacific/Auckland')
    rows = [_counted(datetime(2026, m, 15, 12, tzinfo=zone), 100, 'business' if m % 2 else 'personal') for m in range(1, 13)]
    # Stored in UTC: 11:00 on December 31 is midnight in Auckland.
    exact = [_odo(datetime(2025, 12, 31, 11, tzinfo=timezone.utc), 1000), _odo(datetime(2026, 12, 31, 11, tzinfo=timezone.utc), 13000)]
    _odometer_backed(_both(tmp_path, rows, [], exact, zone), 12000, False)
    # The same instants a day later in UTC are no longer on the boundary.
    late = [_odo(datetime(2025, 12, 1, tzinfo=timezone.utc), 0), _odo(datetime(2026, 1, 1, 11, tzinfo=timezone.utc), 1000),
            _odo(datetime(2027, 1, 1, 11, tzinfo=timezone.utc), 13000)]
    line = _both(tmp_path, rows, [], late, zone)
    assert line.interpolated is True and line.denominator_source == 'odometer'


def _annual_page(tmp_path, rows, readings):
    renderer, reservation = populated(tmp_path, sorted(rows, key=lambda r: r['started_at']), [], readings, 'annual_html')
    text(renderer, 'csp_nonce', 'nonce')
    try:
        return renderer.budget.path(renderer.render()['path']).read_text()
    finally:
        renderer.close(); reservation.release()


JAN_26, JAN_27 = 'No odometer value for January 1, 2026: ', 'No odometer value for January 1, 2027: '


@pytest.mark.parametrize(('points', 'reason'), [
    # Both readings around a boundary are more than 31 days from it.
    ([((2025, 11, 22), 0), ((2026, 2, 11), 2000), ((2027, 1, 1), 13000)],
     JAN_26 + 'the nearest reading is 40 days before.'),
    ([((2026, 1, 1), 0), ((2026, 11, 20), 9000), ((2027, 2, 10), 13000)],
     JAN_27 + 'the nearest reading is 40 days after.'),
    # Readings on one side only.
    ([((2026, 1, 21), 100), ((2027, 1, 1), 13000)],
     JAN_26 + 'the nearest reading is 20 days after, with trips before it.'),
    ([((2026, 1, 1), 100), ((2026, 12, 1), 13000)],
     JAN_27 + 'the nearest reading is 31 days before, with trips after it.'),
    ([((2025, 12, 31), 100)],
     JAN_26 + 'the nearest reading is 1 day before, with none after that date. '
     + JAN_27 + 'the nearest reading is 366 days before, with none after that date.'),
    ([((2027, 1, 3), 100)],
     JAN_26 + 'the nearest reading is 367 days after, with none before that date. '
     + JAN_27 + 'the nearest reading is 2 days after, with none before that date.'),
    # Refused spans.
    ([((2026, 1, 1), 1000), ((2026, 6, 1), 900), ((2027, 1, 1), 9000)],
     'An odometer reading is lower than the one before it.'),
    ([((2026, 1, 1), 1000), ((2027, 1, 1), 1000)], 'The calculated odometer span shows no increase.'),
    ([((2026, 1, 1), 1000), ((2027, 1, 1), 1010)],
     'The calculated odometer span is smaller than the recorded business miles.'),
])
def test_provisional_year_says_why_on_the_annual_page_only(tmp_path, points, reason):
    from app.api_expenses import ExpenseComparison as ApiComparison
    rows = [{**trip(0, 2), **row, 'ended_at': row['started_at'], 'purpose': 'work'} for row in _year_trips()]
    readings = [_odo(_local(*when), miles) for when, miles in points]
    page = _annual_page(tmp_path, rows, readings)
    assert '<td>Provisional' in page
    assert f'report-provisional-reason">{NAMES[2]} is Provisional: {reason}</p>' in page

    line = _both(tmp_path, rows, [], readings)
    assert line.provisional is True and line.provisional_reason == reason
    assert 'provisional_reason' not in ApiComparison.model_fields
    renderer, reservation = populated(tmp_path, rows, [], readings)
    try:
        workbook = normalize(renderer.budget.path(renderer.render()['path']).read_bytes())
    finally:
        renderer.close(); reservation.release()
    in_year = [row for row in readings if _local(2026, 1, 1) <= row['recorded_at'] <= _local(2027, 1, 1)]
    without = build_expense_report(2026, rows, [], readings, RATES, TZ)
    without = replace(without, comparisons=[replace(line, provisional_reason=None)])
    assert workbook == normalize(to_report_xlsx(
        build_annual_report(rows, RATES, TZ, 2026), rows, RATES, TZ, coverage(rows, in_year), without, []))


def test_single_reading_serving_both_boundaries_is_named_as_the_reason(tmp_path):
    page = _annual_page(tmp_path, [_counted(_local(2026, 6, 1), 10)], [_odo(_local(2026, 6, 1), 5000)])
    assert 'One odometer reading serves both ends of the year, so it measures no distance.' in page


PACIFIC = ZoneInfo('America/Los_Angeles')


@pytest.mark.parametrize(('before', 'after', 'expected'), [
    # 61 days 1 hour before (the clocks changed) against 61 days 30 minutes after.
    ((2025, 11, 1), (2026, 3, 3, 0, 30), 'more than 61 days after'),
    # The same two wall-clock dates without the half hour are exact.
    ((2025, 11, 1), (2026, 3, 3), '61 days after'),
    ((2025, 11, 2), (2026, 4, 1), 'more than 60 days before'),
    # Just outside the window the anchor rule allows.
    ((2025, 11, 29, 23, 59), (2026, 2, 5), 'more than 32 days before'),
    ((2025, 11, 30, 23, 59), (2026, 2, 5), 'more than 31 days before'),
])
def test_reason_measures_distance_as_the_anchor_rule_does(tmp_path, before, after, expected):
    readings = [_odo(_local(*before, tz=PACIFIC), 0), _odo(_local(*after, tz=PACIFIC), 2000),
                _odo(_local(2027, 1, 1, tz=PACIFIC), 13000)]
    line = _both(tmp_path, _year_trips(), [], readings, PACIFIC)
    assert line.provisional_reason == JAN_26 + f'the nearest reading is {expected}.'


def test_reason_for_a_reading_hours_from_the_boundary(tmp_path):
    readings = [_odo(_local(2025, 12, 31, 18), 100)]
    reason = _both(tmp_path, _year_trips(), [], readings).provisional_reason
    assert JAN_26 + 'the nearest reading is less than a day before, with none after that date.' in reason


def test_equal_readings_inside_the_year_claim_nothing_about_the_whole_year(tmp_path):
    readings = [_odo(_local(2026, 3, 1), 5000), _odo(_local(2026, 9, 1), 5000)]
    line = _both(tmp_path, [_counted(_local(2026, 6, 1), 10)], [], readings)
    _provisional(line, invalid=True)
    assert line.provisional_reason == 'The calculated odometer span shows no increase.'


@pytest.mark.parametrize('miles', [float('inf'), float('-inf'), float('nan'), 1e305])
def test_unusable_start_leaves_a_non_finite_end_reading_unread(tmp_path, miles):
    # A trip before the first reading leaves no start value, so the end is
    # never estimated and an infinite reading there cannot fail the report.
    readings = [_odo(_local(2026, 12, 20), miles), _odo(_local(2027, 1, 3), 9000)]
    if miles != miles:
        readings.pop()  # The rollback check compares neighbors.
    line = _both(tmp_path, [_counted(_local(2026, 3, 1), 10)], [], readings)
    _provisional(line)
    assert line.provisional_reason == JAN_26 + 'the nearest reading is 353 days after, with trips before it.'


@pytest.mark.parametrize('rollback', [True, False])
@pytest.mark.parametrize('end', ['NaN', 'sNaN', 'Infinity', '-Infinity', '1E+400', '5'])
@pytest.mark.parametrize('start', ['NaN', 'sNaN', 'Infinity', '-Infinity', '1E+400', '5'])
def test_reason_for_a_refused_span_never_raises(start, end, rollback):
    span = OdometerSpan(Decimal(start), Decimal(end), {}, {}, False)
    assert provisional_reason(span, rollback, _local(2026, 1, 1), _local(2027, 1, 1), *[None] * 6)


@pytest.mark.parametrize('stamp', [datetime.min, datetime.max])
def test_reason_for_a_reading_at_the_end_of_the_calendar_never_raises(stamp):
    row = {'recorded_at': stamp.replace(tzinfo=TZ), 'odometer_m': 1.0}
    early = stamp == datetime.min
    sides = (row, None, row, None) if early else (None, row, None, row)
    assert JAN_26 in provisional_reason(None, False, _local(2026, 1, 1), _local(2027, 1, 1), *sides, None, None)


def test_rise_lost_to_rounding_is_described_as_the_calculated_span(tmp_path):
    # The last reading is higher, but a microsecond's share of the rise is lost.
    stamps = [_local(2026, 1, 1), _local(2027, 1, 1) - timedelta(microseconds=1), _local(2027, 12, 31)]
    readings = [{**_odo(stamp, 0), 'odometer_m': meters}
                for stamp, meters in zip(stamps, [1e15, 1e15, math.nextafter(1e15, math.inf)])]
    line = _both(tmp_path, [_counted(_local(2026, 6, 1), 10, 'personal')], [], readings)
    _provisional(line, invalid=True)
    assert line.provisional_reason == 'The calculated odometer span shows no increase.'


@pytest.mark.parametrize('year', [1944, 1943])
def test_reason_for_a_reading_at_a_repeated_midnight(year):
    # Phoenix set its clocks back just after midnight on January 1, 1944.
    zone = ZoneInfo('America/Phoenix')
    row = {'recorded_at': datetime(1944, 1, 1, 6, tzinfo=timezone.utc), 'odometer_m': 1.0}
    sides = (row, None, row, None) if year == 1944 else (None, row, None, row)
    inputs = (datetime(year, 1, 1, tzinfo=zone), datetime(year + 1, 1, 1, tzinfo=zone), *sides, None, None)
    assert odometer_span(*inputs) is None
    side = 'after' if year == 1944 else 'before'
    assert ('No odometer value for January 1, 1944: the clocks changed around midnight, '
            f'so the reading at that time needs one {side} it too.') in provisional_reason(None, False, *inputs)


def test_reason_accepts_naive_times():
    row = {'recorded_at': datetime(2026, 12, 31), 'odometer_m': 1.0}
    inputs = (datetime(2026, 1, 1), datetime(2027, 1, 1), None, row, row, None, datetime(2026, 3, 1), datetime(2026, 3, 1))
    assert odometer_span(*inputs) is None
    assert provisional_reason(None, False, *inputs) == (
        JAN_26 + 'the nearest reading is 364 days after, with trips before it.')


@pytest.mark.parametrize('row', [
    {}, {'recorded_at': None}, {'recorded_at': 'soon'}, 'row', 5,
])
def test_reason_for_malformed_readings_is_left_out(row):
    inputs = (_local(2026, 1, 1), _local(2027, 1, 1), row, row, row, row, None, None)
    assert provisional_reason(None, False, *inputs) is None


def test_reason_for_a_malformed_span_or_missing_inputs_is_left_out():
    assert provisional_reason('span', False, *[None] * 8) is None
    assert provisional_reason(OdometerSpan(None, 1.0, {}, {}, False), False, *[None] * 8) is None
    assert provisional_reason(None, False) is None


@pytest.mark.parametrize(('points', 'status'), [
    ([], 'Provisional'),
    ([((2026, 1, 1), 0), ((2027, 1, 1), 13000)], 'Odometer-backed'),
    ([((2025, 12, 20), 0), ((2026, 1, 10), 500), ((2027, 1, 1), 13000)], 'Odometer-backed'),
])
def test_no_reason_without_readings_or_with_an_anchored_year(tmp_path, points, status):
    page = _annual_page(tmp_path, _year_trips(), [_odo(_local(*when), miles) for when, miles in points])
    assert f'<td>{status}</td>' in page
    assert 'report-provisional-reason' not in page


def _expense_row(i, category, amount, treatment='fully_business', vid=2):
    return dict(id=i, vehicle_id=vid, vehicle_name=NAMES[vid], incurred_on=date(2026, 6, 1), amount=Decimal(amount),
                category=category, treatment=treatment)


def test_fully_business_fuel_counts_toward_actual_total_only(tmp_path):
    rows = [_counted(_local(2026, 6, 15, 12), 100, 'business'), _counted(_local(2026, 6, 16, 12), 100, 'personal')]
    expenses = [_expense_row(1, 'fuel', '50.00'), _expense_row(2, 'parking', '20.00'), _expense_row(3, 'tolls', '5.00'),
                _expense_row(4, 'fuel', '100.00', 'business_use_allocated')]
    line = _both(tmp_path, rows, expenses, [])
    assert line.fully_business_expenses == Decimal('75.00')
    assert line.standard_extras == Decimal('25.00')
    assert line.standard_total == Decimal('95.00')
    assert line.actual_total == Decimal('125.00')
    assert ('Fully-business expenses other than parking and tolls ($50.00) count toward the actual-method '
            'total only; the standard mileage rate already covers them.') in comparison_caveat_lines([line])


def test_fully_business_parking_and_tolls_join_both_totals_without_caveat(tmp_path):
    rows = [_counted(_local(2026, 6, 15, 12), 100, 'business'), _counted(_local(2026, 6, 16, 12), 100, 'personal')]
    expenses = [_expense_row(1, 'parking', '20.00'), _expense_row(2, 'tolls', '5.00')]
    line = _both(tmp_path, rows, expenses, [])
    assert line.standard_total == Decimal('95.00')
    assert line.actual_total == Decimal('25.00')
    assert not any('other than parking and tolls' in c for c in comparison_caveat_lines([line]))


def test_report_fold_counts_unclassified_only_after_the_not_my_vehicle_skip():
    from app.report_renderer import Fold
    rows = [_counted(_local(2026, 3, 1, 12), category='unclassified', exclusion='not_my_vehicle'),
            _counted(_local(2026, 3, 2, 12), category='unclassified', exclusion='not_deductible'),
            _counted(_local(2026, 3, 3, 12), category='unclassified')]
    fold = Fold(date(2026, 1, 1), date(2026, 12, 31), TZ)
    for row in rows: fold.add(row)
    report = fold.report(RATES, [], True)
    assert report.caveats.unclassified_trips == 2
    assert report.caveats == build_annual_report(rows, RATES, TZ, 2026).caveats
