"""Overflow notes and logical navigation retain identities and completeness."""
from copy import deepcopy
import json

import pytest
from sqlalchemy import select

from app.models.unified_finance import UnifiedFinanceNote, UnifiedFinanceControl
from app.services import unified_finance_notes as notes, unified_finance_store as store
from app.services.unified_finance_directory import directory_rows, display_plan
from app.services.unified_finance_partition_directory import (
    prepare_partition_navigation, PARTITION_DIRECTORY, CASE_DIRECTORY_KEY,
    prepare_case_navigation, case_navigation_rows,
    activate_partition_navigation, case_activation_plan, NAVIGATION_STATE, UNPUBLISHED_BATCH,
)
from tests.test_unified_finance_notes import prepare
from tests.test_unified_finance_directory import bindings, snapshot, result
from app.services.unified_finance_catalog import get_catalog


class NotesClient:
    def __init__(self, batch_id):
        self.state = {'tables': {'review': {'app_token': 'APP1', 'table_id': 'tblA'},
                                'review__part_002': {'app_token': 'APP1', 'table_id': 'tblB'}},
                      'table_partitions': {'review': ['review', 'review__part_002']}, 'rolling': {}}
        self.rows, self.reads = {}, []
        for physical, identity, text in [('review', 'reserve:1', 'AI软件订阅'),
                                         ('review__part_002', 'logistics:1', '物流费用')]:
            logical = 'input_components:' + identity
            self.state['rolling'][physical] = {'rows': {logical: {'record_id': 'same-record-id', 'batch_id': batch_id}}}
            self.rows[physical] = [{'record_id': 'same-record-id', 'fields': {
                '记录编号': f'{batch_id}:{logical}', '批次': str(batch_id), '你的备注': text}}]

    def records(self, key):
        self.reads.append(key)
        return deepcopy(self.rows[key])

    def request(self, *args, **kwargs):
        pytest.fail('note reader must never write externally')


def note_catalog(monkeypatch):
    monkeypatch.setattr(notes.catalog, 'get_catalog', lambda: {'tables': [
        {'table_key': 'review', 'dataset': 'input_components'}], 'support_tables': []})
    monkeypatch.setattr(notes.catalog, 'can_write_note', lambda key: True)


def test_all_parts_pull_once_even_when_remote_record_ids_are_equal(finance_db_session, monkeypatch):
    note_catalog(monkeypatch)
    _, batch = prepare(finance_db_session)
    client = NotesClient(batch.id)
    first = notes.pull_feishu_notes(finance_db_session, client, batch_id=batch.id, remote_batch_id=batch.id)
    assert first['imported'] == 2 and client.reads == ['review', 'review__part_002']
    cursors = finance_db_session.scalars(select(UnifiedFinanceControl).where(
        UnifiedFinanceControl.key.like('feishu_note_cursor:%'))).all()
    assert len(cursors) == 2
    assert {c.key for c in cursors} == {'feishu_note_cursor:' + store.digest([part, 'same-record-id'])[:40]
        for part in ('review', 'review__part_002')}
    again = notes.pull_feishu_notes(finance_db_session, client, batch_id=batch.id, remote_batch_id=batch.id)
    assert again['imported'] == 0 and again['unchanged'] == 2
    assert len(finance_db_session.scalars(select(UnifiedFinanceNote)).all()) == 2


def test_first_part_cursor_survives_expansion_and_retired_overflow_note_clear_is_seen(finance_db_session, monkeypatch):
    note_catalog(monkeypatch)
    _, batch = prepare(finance_db_session)
    client = NotesClient(batch.id)
    client.state['table_partitions'].clear()
    first = notes.pull_feishu_notes(finance_db_session, client, batch_id=batch.id, remote_batch_id=batch.id)
    assert first['imported'] == 1
    client.state['table_partitions']['review'] = ['review', 'review__part_002']
    expanded = notes.pull_feishu_notes(finance_db_session, client, batch_id=batch.id+1, remote_batch_id=batch.id+1)
    assert expanded['imported'] == 1 and expanded['retired_imported'] == 1 and expanded['retired_checked'] == 2
    client.rows['review__part_002'][0]['fields']['你的备注'] = ''
    cleared = notes.pull_feishu_notes(finance_db_session, client, batch_id=batch.id+1, remote_batch_id=batch.id+1,
        table_keys=['review__part_002'], records_reader=client.records)
    assert cleared['retired_imported'] == 1
    latest = store.latest_notes(finance_db_session, 'input_components')
    assert latest['logistics:1']['note'] == '' and latest['logistics:1']['row_version'] == 2
    assert latest['reserve:1']['row_version'] == 1


def test_overflow_concurrent_erp_note_does_not_overwrite_either_editor(finance_db_session, monkeypatch):
    note_catalog(monkeypatch)
    _, batch = prepare(finance_db_session)
    client = NotesClient(batch.id)
    notes.pull_feishu_notes(finance_db_session, client, batch_id=batch.id, remote_batch_id=batch.id)
    notes.save_note(finance_db_session, batch_id=batch.id, table_key='input_components', row_id='logistics:1',
                    note='人工确认物流', expected_revision=1, author='tester')
    client.rows['review__part_002'][0]['fields']['你的备注'] = '另一份物流说明'
    report = notes.pull_feishu_notes(finance_db_session, client, batch_id=batch.id, remote_batch_id=batch.id)
    assert len(report['conflicts']) == 1
    assert store.latest_notes(finance_db_session, 'input_components')['logistics:1']['note'] == '人工确认物流'
    assert client.rows['review__part_002'][0]['fields']['你的备注'] == '另一份物流说明'


@pytest.mark.parametrize('changed_note', [False, True])
def test_restored_partition_identity_resolves_current_and_legacy_identity_markers(finance_db_session, monkeypatch, changed_note):
    note_catalog(monkeypatch)
    _, batch = prepare(finance_db_session)
    client = NotesClient(batch.id)
    notes.pull_feishu_notes(finance_db_session, client, batch_id=batch.id, remote_batch_id=batch.id)
    fields = client.rows['review__part_002'][0]['fields']
    original = fields['记录编号']
    fields['记录编号'] = 'damaged-identity'
    damaged = notes.pull_feishu_notes(finance_db_session, client, batch_id=batch.id, remote_batch_id=batch.id)
    assert len(damaged['source_missing']) == 1
    canonical_key = 'feishu_note_active_conflict:' + store.digest(['input_components', 'logistics:1'])[:40]
    owner_key = notes._identity_conflict_key('review', 'review__part_002', 'input_components:logistics:1', 'same-record-id')
    active = store.control(finance_db_session, owner_key)
    assert active and not active.payload.get('resolved')
    legacy_key = 'feishu_note_active_conflict:' + store.digest(['review', 'input_components:logistics:1'])[:40]
    old_payload = {key: deepcopy(value) for key, value in active.payload.items() if key != 'owner'}
    finance_db_session.add(UnifiedFinanceControl(key=legacy_key, revision=0, payload=old_payload))
    finance_db_session.add(UnifiedFinanceControl(key=canonical_key, revision=0, payload=deepcopy(old_payload)))
    finance_db_session.flush()
    fields['记录编号'] = original
    if changed_note:
        fields['你的备注'] = '人工确认物流'
    restored = notes.pull_feishu_notes(finance_db_session, client, batch_id=batch.id, remote_batch_id=batch.id)
    assert not restored['source_missing'] and not restored['conflicts']
    assert restored['imported'] == int(changed_note)
    assert all(store.control(finance_db_session, key).payload['resolved'] for key in (canonical_key, legacy_key, owner_key))
    assert notes.note_statuses(finance_db_session, 'input_components').get('logistics:1', {}).get('note_state') != 'conflict'


@pytest.mark.parametrize('also_break_mirror', [False, True])
def test_identity_conflicts_belong_to_exact_owner_and_unchanged_polls_do_not_churn(finance_db_session, monkeypatch, also_break_mirror):
    monkeypatch.setattr(notes.catalog, 'get_catalog', lambda: {'tables': [
        {'table_key': 'review', 'dataset': 'input_components'},
        {'table_key': 'mirror', 'dataset': 'input_components'}], 'support_tables': []})
    monkeypatch.setattr(notes.catalog, 'can_write_note', lambda key: True)
    _, batch = prepare(finance_db_session)
    client = NotesClient(batch.id)
    client.state['tables']['mirror'] = {'app_token': 'APP1', 'table_id': 'tblMirror'}
    client.state['rolling']['mirror'] = deepcopy(client.state['rolling']['review'])
    client.rows['mirror'] = deepcopy(client.rows['review'])
    def pull():
        return notes.pull_feishu_notes(finance_db_session, client, batch_id=batch.id, remote_batch_id=batch.id)
    pull()
    original = client.rows['review'][0]['fields']['记录编号']
    client.rows['review'][0]['fields']['记录编号'] = 'broken-review'
    if also_break_mirror:
        client.rows['mirror'][0]['fields']['记录编号'] = 'broken-mirror'
    first = pull()
    assert len(first['source_missing']) == 1 + int(also_break_mirror)
    revision = store.control(finance_db_session, 'publication').revision
    for _ in range(3):
        assert len(pull()['source_missing']) == 1 + int(also_break_mirror)
        assert store.control(finance_db_session, 'publication').revision == revision
        assert notes.note_statuses(finance_db_session, 'input_components')['reserve:1']['note_state'] == 'conflict'
        assert '记录关联信息' in notes.note_statuses(finance_db_session, 'input_components')['reserve:1']['note_reason']
    client.rows['review'][0]['fields']['记录编号'] = original
    restored = pull()
    assert len(restored['source_missing']) == int(also_break_mirror)
    statuses = notes.note_statuses(finance_db_session, 'input_components')
    assert (statuses.get('reserve:1', {}).get('note_state') == 'conflict') == also_break_mirror
    if also_break_mirror:
        client.rows['mirror'][0]['fields']['记录编号'] = original
        assert not pull()['source_missing']
    assert notes.note_statuses(finance_db_session, 'input_components').get('reserve:1', {}).get('note_state') != 'conflict'
    revision = store.control(finance_db_session, 'publication').revision
    pull()
    assert store.control(finance_db_session, 'publication').revision == revision


@pytest.mark.parametrize('change,error', [('missing_table', 'note_partition_table_missing'),
    ('duplicate_owner', 'duplicate_partition_note_owner'), ('bad_parts', 'invalid_table_partition_identity')])
def test_invalid_partition_ownership_fails_before_any_note_write(finance_db_session, monkeypatch, change, error):
    note_catalog(monkeypatch)
    _, batch = prepare(finance_db_session)
    client = NotesClient(batch.id)
    if change == 'missing_table':
        del client.state['tables']['review__part_002']
    elif change == 'duplicate_owner':
        client.state['rolling']['review__part_002']['rows'] = deepcopy(client.state['rolling']['review']['rows'])
    else:
        client.state['table_partitions']['review'] = ['review', 'foreign']
    with pytest.raises(ValueError, match=error):
        notes.pull_feishu_notes(finance_db_session, client, batch_id=batch.id, remote_batch_id=batch.id)
    assert not finance_db_session.scalars(select(UnifiedFinanceNote)).all()


class NavigationClient:
    def __init__(self, logical='expenses', count=2):
        self.parts = {logical: [logical] + [logical + f'__part_{n:03d}' for n in range(2, count+1)]}
        self.state = {'table_partitions': deepcopy(self.parts), 'tables': {
            physical: {'app_token': 'APP1', 'table_id': f'tblPart{n}'}
            for n, physical in enumerate(self.parts[logical])}}
        self.schemas, self.views, self.calls = {}, {}, []
        self.bad_filter = False
        self.bad_hidden = False
        self.checkpoints = []
        self.timeout_patch = None

    def checkpoint(self, state):
        self.checkpoints.append(deepcopy(state))

    def ensure_tables(self, base, specs):
        self.calls.append(('ensure_tables', base))
        for spec in specs:
            self.state['tables'].setdefault(spec['key'], {'app_token': 'APPNAV', 'table_id': 'tblNavigation' + str(len(self.state['tables']))})
            self.schemas.setdefault(spec['key'], {field['field_name']: {**deepcopy(field), 'field_id': f'fld{n}'}
                for n, field in enumerate(spec['fields'])})

    def fields(self, key):
        return deepcopy(self.schemas.get(key, {'你的备注': {'field_id': 'fldNote', 'type': 1},
            '内容/订单': {'field_id': 'fldName', 'type': 1}}))

    def ensure_field(self, key, column):
        self.schemas.setdefault(key, {})[column['field_name']] = {**deepcopy(column), 'field_id': 'fldNew'}
        return deepcopy(self.schemas[key][column['field_name']])

    def named_view(self, key, name):
        view = self.views.setdefault((key, name), {'view_id': 'vewNav' + str(len(self.views))})
        return deepcopy(view)

    def table_path(self, key):
        return '/tables/' + self.state['tables'][key]['table_id']

    def request(self, method, path, **kwargs):
        self.calls.append((method, path))
        view = next(v for v in self.views.values() if path.endswith('/' + v['view_id']))
        if method == 'PATCH':
            if self.timeout_patch == 'before':
                self.timeout_patch = None
                raise TimeoutError('unknown view activation')
            view.update(deepcopy(kwargs['json']))
            if self.timeout_patch == 'after':
                self.timeout_patch = None
                raise TimeoutError('view activation accepted response lost')
        result = deepcopy(view)
        if self.bad_filter and method == 'GET' and result.get('property'):
            result['property']['filter_info']['conjunction'] = 'or'
        if self.bad_hidden and method == 'GET' and result.get('property'):
            result['property']['hidden_fields'] = []
        return {'view': result}

    def current_view_url(self, key):
        table = self.state['tables'][key]
        return f'https://my.feishu.cn/base/{table["app_token"]}?table={table["table_id"]}&view=vewCurrent'

    def retained_notes_view(self, key, **kwargs):
        return self.current_view_url(key).replace('vewCurrent', 'vewRetained')


def test_unsplit_navigation_makes_no_api_calls():
    client = NavigationClient(count=1)
    assert prepare_partition_navigation(client, get_catalog(), client.parts, 7, {'expenses': 1}) == {
        'bindings_override': {}, 'sealed_tables': {}, 'activation_plan': []}
    assert not client.calls and PARTITION_DIRECTORY not in client.state['tables']


def test_split_case_navigation_never_enters_the_sealed_financial_index():
    client = NavigationClient(logical='control_06', count=2)
    assert prepare_partition_navigation(client, get_catalog(), client.parts, 7, {}) == {
        'bindings_override': {}, 'sealed_tables': {}, 'activation_plan': []}
    assert not client.calls and PARTITION_DIRECTORY not in client.state['tables']


def test_one_shared_index_lists_all_current_parts_and_retained_note_views():
    client = NavigationClient()
    nav = prepare_partition_navigation(client, get_catalog(), client.parts, 7,
        {'expenses': 18000, 'expenses__part_002': 0})
    assert [call for call in client.calls if call[0] == 'ensure_tables'] == [('ensure_tables', 'finance_results')]
    rows = nav['sealed_tables'][PARTITION_DIRECTORY]
    assert len(rows) == 4 and len({r['记录编号'] for r in rows}) == 4
    assert {r['记录数'] for r in rows if r['分类'] == '当前明细'} == {18000, 0}
    assert all('你的备注' not in row for row in rows)
    assert all('记录数' not in row for row in rows if row['分类'] == '留存备注')
    activate_partition_navigation(client, nav['activation_plan'])
    conditions = next(iter(client.views.values()))['property']['filter_info']
    assert conditions['conjunction'] == 'and' and len(conditions['conditions']) == 2
    assert {tuple(json.loads(c['value'])) for c in conditions['conditions']} == {('expenses',), ('7',)}
    override = nav['bindings_override']['expenses']
    assert override['part_count'] == 2 and override['current_rows'] == 18000
    main_bindings = bindings(); main_bindings.update(nav['bindings_override'])
    main = directory_rows(get_catalog(), main_bindings, snapshot(), result(), 7)['finance_results_directory']
    target = next(row for row in main if row['来源编号'] == 'expenses')
    assert target['表格链接']['text'] == '打开全部明细'
    assert target['表格链接']['link'] == override['feishu_url']
    assert '共2张明细' in target['处理结果']
    layout = display_plan({'key': PARTITION_DIRECTORY}, client.fields(PARTITION_DIRECTORY))
    assert set(layout['visible_fields']) == {'内容/订单', '分类', '表格链接', '记录数', '处理结果', '日期'}
    assert not layout['editable_fields']


@pytest.mark.parametrize('mutation,error', [('missing_count', 'partition_navigation_count_missing'),
    ('bool_count', 'partition_navigation_count_missing'), ('missing_part', 'partition_navigation_table_missing'),
    ('route_changed', 'partition_navigation_route_changed')])
def test_bad_navigation_inputs_fail_before_remote_changes(mutation, error):
    client = NavigationClient()
    counts = {'expenses': 1, 'expenses__part_002': 2}
    parts = deepcopy(client.parts)
    if mutation == 'missing_count':
        del counts['expenses__part_002']
    elif mutation == 'bool_count':
        counts['expenses__part_002'] = True
    elif mutation == 'missing_part':
        del client.state['tables']['expenses__part_002']
    else:
        client.state['table_partitions']['expenses'] = ['expenses']
    with pytest.raises(ValueError, match=error):
        prepare_partition_navigation(client, get_catalog(), parts, 7, counts)
    assert not client.calls


def test_navigation_or_filter_is_rejected_after_exact_readback():
    client = NavigationClient(); client.bad_filter = True
    with pytest.raises(ValueError, match='partition_directory_filter_readback_failed'):
        prepare_partition_navigation(client, get_catalog(), client.parts, 7,
            {'expenses': 1, 'expenses__part_002': 2})


def test_navigation_rejects_remote_visibility_that_reveals_technical_columns():
    client = NavigationClient(); client.bad_hidden = True
    with pytest.raises(ValueError, match='partition_directory_visibility_readback_failed'):
        prepare_partition_navigation(client, get_catalog(), client.parts, 7,
            {'expenses': 1, 'expenses__part_002': 2})


def test_case_navigation_is_stable_from_one_part_and_separate_from_sealed_finance_navigation():
    client = NavigationClient()
    finance = prepare_partition_navigation(client, get_catalog(), client.parts, 7,
        {'expenses': 18000, 'expenses__part_002': 10})
    original_finance = deepcopy(finance)
    client.state['tables']['control_06'] = {'app_token': 'APP1', 'table_id': 'tblCase1'}
    initial = prepare_case_navigation(client, 7)
    assert initial['part_count'] == 1 and initial['partition_navigation'] and initial['operational']
    assert initial['table_id'] != finance['bindings_override']['expenses']['table_id']
    client.state['table_partitions']['control_06'] = ['control_06', 'control_06__part_002']
    client.state['tables']['control_06__part_002'] = {'app_token': 'APP1', 'table_id': 'tblCase2'}
    expanded = case_navigation_rows(client, 7, ['control_06', 'control_06__part_002'],
        {'control_06': 18000, 'control_06__part_002': 4})
    assert len(expanded) == 2 and all(row['来源编号'] == 'control_06' for row in expanded)
    assert sum(row['记录数'] for row in expanded) == 18004
    assert all('你的备注' not in row for row in expanded)
    later = prepare_case_navigation(client, 8)
    assert later['feishu_url'] == initial['feishu_url'] and later['table_id'] == initial['table_id']
    assert later['part_count'] == 2
    assert finance == original_finance
    assert PARTITION_DIRECTORY in client.state['tables'] and CASE_DIRECTORY_KEY in client.state['tables']
    b = bindings(); b['control_06'] = initial
    master = directory_rows(get_catalog(), b, snapshot(), result(), 7)['finance_results_directory']
    assert next(row for row in master if row['来源编号'] == 'control_06')['表格链接']['text'] == '打开全部明细'


def test_case_navigation_requires_preparation_and_exact_counts():
    client = NavigationClient(logical='control_06', count=1)
    with pytest.raises(ValueError, match='case_partition_navigation_not_prepared'):
        case_navigation_rows(client, 7, ['control_06'], {'control_06': 1})
    prepare_case_navigation(client, 7)
    with pytest.raises(ValueError, match='partition_navigation_count_missing'):
        case_navigation_rows(client, 7, ['control_06'], {})
    with pytest.raises(ValueError, match='partition_navigation_route_changed'):
        case_navigation_rows(client, 7, ['control_06', 'control_06__part_002'], {'control_06': 1})
    with pytest.raises(ValueError, match='invalid_partition_navigation_plan'):
        case_navigation_rows(client, 7, ['control_06'], [('control_06', 1)])


@pytest.mark.parametrize('mutation,error', [('missing_part', 'partition_navigation_table_missing'),
    ('bad_route', 'invalid_table_partition_identity')])
def test_invalid_case_navigation_ownership_fails_before_metadata_write(mutation, error):
    client = NavigationClient(logical='control_06', count=2)
    if mutation == 'missing_part':
        del client.state['tables']['control_06__part_002']
    else:
        client.state['table_partitions']['control_06'] = ['control_06', 'foreign']
    with pytest.raises(ValueError, match=error):
        prepare_case_navigation(client, 7)
    assert not client.calls


def view_batch(client, key=PARTITION_DIRECTORY):
    view = next(value for (directory, _), value in client.views.items() if directory == key)
    batch_field = client.fields(key)['批次']['field_id']
    condition = next(c for c in view['property']['filter_info']['conditions'] if c['field_id'] == batch_field)
    return json.loads(condition['value'])[0]


def test_candidate_prepare_and_abandonment_keep_prior_verified_filter_and_use_bounded_two_slots():
    client = NavigationClient()
    counts = {'expenses': 1, 'expenses__part_002': 2}
    first = prepare_partition_navigation(client, get_catalog(), client.parts, 7, counts)
    assert view_batch(client) == UNPUBLISHED_BATCH
    activate_partition_navigation(client, first['activation_plan'])
    assert view_batch(client) == '7'
    patches = sum(call[0] == 'PATCH' for call in client.calls)
    second = prepare_partition_navigation(client, get_catalog(), client.parts, 8, counts)
    assert view_batch(client) == '7'
    assert sum(call[0] == 'PATCH' for call in client.calls) == patches
    # Candidate preparation/failure never touches the verified slot's rows.
    def identities(value):
        return {r['记录编号'].split(':', 1)[1] for r in value['sealed_tables'][PARTITION_DIRECTORY]}
    assert not identities(first) & identities(second)
    abandoned = prepare_partition_navigation(client, get_catalog(), client.parts, 9, counts)
    assert identities(second) == identities(abandoned) and view_batch(client) == '7'
    with pytest.raises(ValueError, match='activation_plan_changed'):
        activate_partition_navigation(client, second['activation_plan'])
    activate_partition_navigation(client, abandoned['activation_plan'])
    third = prepare_partition_navigation(client, get_catalog(), client.parts, 10, counts)
    assert identities(third) == identities(first) and view_batch(client) == '9'
    assert len(client.views) == 1


@pytest.mark.parametrize('timeout', ['before', 'after'])
def test_unknown_activation_is_never_replayed_and_can_be_adopted_from_exact_readback(timeout):
    client = NavigationClient()
    counts = {'expenses': 1, 'expenses__part_002': 2}
    first = prepare_partition_navigation(client, get_catalog(), client.parts, 7, counts)
    activate_partition_navigation(client, first['activation_plan'])
    second = prepare_partition_navigation(client, get_catalog(), client.parts, 8, counts)
    client.timeout_patch = timeout
    state_key = second['activation_plan'][0]['state_key']
    if timeout == 'after':
        activate_partition_navigation(client, second['activation_plan'])
        assert view_batch(client) == '8' and 'pending' not in client.state[NAVIGATION_STATE][state_key]
        return
    with pytest.raises(ValueError, match='activation_unknown_readback_required'):
        activate_partition_navigation(client, second['activation_plan'])
    assert view_batch(client) == '7' and client.state[NAVIGATION_STATE][state_key]['pending']
    patches = sum(call[0] == 'PATCH' for call in client.calls)
    with pytest.raises(ValueError, match='activation_unknown_readback_required'):
        activate_partition_navigation(client, second['activation_plan'])
    assert sum(call[0] == 'PATCH' for call in client.calls) == patches
    # The original in-flight update later becomes visible. Adopt, do not PATCH.
    next(iter(client.views.values()))['property'] = deepcopy(second['activation_plan'][0]['property'])
    receipt = activate_partition_navigation(client, second['activation_plan'])
    assert receipt['atomic_across_views'] is False and view_batch(client) == '8'
    assert sum(call[0] == 'PATCH' for call in client.calls) == patches


def test_operational_case_activation_uses_its_own_two_slots_and_never_activates_finance():
    client = NavigationClient(logical='control_06', count=2)
    initial = prepare_case_navigation(client, 7)
    first = case_navigation_rows(client, 7, client.parts['control_06'], {'control_06': 2, 'control_06__part_002': 1})
    activate_partition_navigation(client, case_activation_plan(client, 7))
    later = prepare_case_navigation(client, 8)
    second = case_navigation_rows(client, 8, client.parts['control_06'], {'control_06': 2, 'control_06__part_002': 1})
    assert later['feishu_url'] == initial['feishu_url'] and view_batch(client, CASE_DIRECTORY_KEY) == '7'
    assert {r['记录编号'].split(':', 1)[1] for r in first}.isdisjoint(r['记录编号'].split(':', 1)[1] for r in second)
    assert PARTITION_DIRECTORY not in client.state['tables']
    activate_partition_navigation(client, case_activation_plan(client, 8))
    assert view_batch(client, CASE_DIRECTORY_KEY) == '8'


def test_full_candidate_failure_after_navigation_write_keeps_old_verified_navigation(monkeypatch):
    from urllib.parse import urlparse, parse_qs
    from tests.test_unified_finance_sharded_adapter import (
        MemoryRollingFeishu, source_for, prepare as full_prepare, execute, forced_partitions,
    )
    forced_partitions(monkeypatch, {'expenses': 2})
    client = MemoryRollingFeishu(); history = []; source = source_for()
    adapter, result, batch, first = full_prepare(client, source, 1, history)
    execute(client, adapter, source, result, batch, first)
    old_binding = deepcopy(history[-1]['expenses'])
    query = parse_qs(urlparse(old_binding['feishu_url']).query)
    table = client.remote.tables[query['table'][0]]; view = table['views'][query['view'][0]]
    old_filter = deepcopy(view['property']); old_rows = deepcopy(table['records'])
    client.state['published_batches'] = [1]
    adapter, result, batch, candidate = full_prepare(client, source, 2, history)
    assert view['property'] == old_filter and table['records'] == old_rows
    client.install_fake_formula_results(candidate); client.remote.archived_batches.add(2)
    verify = candidate['calc'].verify; calls = 0
    def fail_final(*args, **kwargs):
        nonlocal calls
        calls += 1
        value = verify(*args, **kwargs)
        return {**value, 'state': 'failed', 'difference_count': 1} if calls == 2 else value
    monkeypatch.setattr(candidate['calc'], 'verify', fail_final)
    receipt = adapter.execute(snapshot=source, result=result, batch=batch, state={}, checkpoint=lambda value: None)
    assert receipt['state'] == 'failed' and calls == 2
    assert view['property'] == old_filter
    assert all(table['records'][key] == value for key, value in old_rows.items())
    assert sum(r['fields']['批次'] == '2' for r in table['records'].values()) == 4
    assert history[-1]['expenses'] == old_binding
    # Retry with a different batch reuses the inactive slot; rows and views
    # remain bounded rather than accumulating one set per failed candidate.
    adapter, result, batch, third = full_prepare(client, source, 3, history)
    execute(client, adapter, source, result, batch, third)
    assert len(table['records']) == 8
    assert view['property'] != old_filter


def test_case_candidate_readback_failure_does_not_activate_new_operational_slot(monkeypatch):
    from urllib.parse import urlparse, parse_qs
    from tests.test_unified_finance_sharded_adapter import (
        MemoryRollingFeishu, source_for, prepare as full_prepare, execute, forced_partitions,
    )
    forced_partitions(monkeypatch, {'control_06': 2})
    client = MemoryRollingFeishu(); history = []; source = source_for()
    adapter, result, batch, first = full_prepare(client, source, 1, history)
    execute(client, adapter, source, result, batch, first)
    cases = [{'id': f'case{i}', 'source_id': f'source{i}', 'last_checked_at': '2026-12-03T01:00:00',
              'status': 'needs_review', 'resolution': '待核', 'action': '核对原件',
              'retained_amount': {'reserve_cents': 100}} for i in range(3)]
    prior = adapter.finalize_cases({'batch_id': 1, 'state': 'financial_blocked'}, cases)
    query = parse_qs(urlparse(prior['feishu_url']).query)
    table = client.remote.tables[query['table'][0]]; view = table['views'][query['view'][0]]
    old_properties = deepcopy(view['property']); old_rows = deepcopy(table['records'])
    client.state['published_batches'] = [1]
    adapter, result, batch, second = full_prepare(client, source, 2, history)
    execute(client, adapter, source, result, batch, second)
    assert view['property'] == old_properties and table['records'] == old_rows
    readback = adapter._readback
    def broken(client, key, values, batch_id):
        if key == CASE_DIRECTORY_KEY:
            raise ValueError('synthetic_case_navigation_readback_failure')
        return readback(client, key, values, batch_id)
    monkeypatch.setattr(adapter, '_readback', broken)
    with pytest.raises(ValueError, match='synthetic_case_navigation_readback_failure'):
        adapter.finalize_cases({'batch_id': 2, 'state': 'financial_blocked'}, cases)
    assert view['property'] == old_properties
    assert all(table['records'][key] == value for key, value in old_rows.items())
