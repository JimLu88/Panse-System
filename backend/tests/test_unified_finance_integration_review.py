"""Independent local counterexamples for root's external integration layer."""
import copy

import pytest

from app.services.unified_finance_adapter import UnifiedFinanceFeishuAdapter
from app.services.unified_finance_rolling import RollingShadowFeishu
from app.services.unified_finance_directory import project_table
from tests.test_unified_finance_cross_year import cross_year_source
from app.services.unified_finance_engine import calculate
from tests.test_unified_finance_rolling import Remote, row
from tests.test_unified_finance_notes import prepare
from app.services import unified_finance_notes as notes, unified_finance_store as store


class ViewRemote:
    def __init__(self):
        self.views = {}
        self.state = {'tables': {'monthly': {'table_id': 'monthly', 'app_token': 'shadow'}}}
        self.client = RollingShadowFeishu(None, self.state, lambda state: None, archive_check=lambda batch: None)
        self.client.fields = lambda key: {'批次': {'field_id': 'batch', 'type': 1}, '月份': {'field_id': 'month', 'type': 1}}
        self.client.page_all = lambda path: copy.deepcopy(list(self.views.values()))
        self.client.request = self.request

    def request(self, method, path, **kwargs):
        if method == 'POST':
            view = {'view_id': 'v' + str(len(self.views) + 1), **kwargs['json']}
            self.views[view['view_id']] = view
        else:
            view = self.views[path.rsplit('/', 1)[-1]]
            if method == 'PATCH': view.update(copy.deepcopy(kwargs['json']))
        return {'view': copy.deepcopy(view)}


def test_all_history_projection_current_view_filters_report_year():
    raw = cross_year_source(); result = calculate(raw)
    rows = project_table({'dataset': 'months', 'table_key': 'monthly'}, raw, result, 1)
    assert {r['月份'] for r in rows} == {'2025-12', '2026-12'}
    remote = ViewRemote()
    remote.client.fixed_view('monthly', 1, year=2026, visible_fields={'月份'})
    current = next(v for v in remote.views.values() if v['view_name'] == '当前核对')
    filters = current['property']['filter_info']
    assert filters['conjunction'] == 'and'
    assert len(filters['conditions']) == 2
    assert any(c['field_id'] == 'batch' and c['operator'] == 'is' for c in filters['conditions'])
    assert any(c['field_id'] == 'month' and c['operator'] == 'contains' and '2026-' in c['value']
               for c in filters['conditions'])


def test_retained_note_filter_omits_value_as_required_by_live_feishu():
    # Real API returned 1254001 for isNotEmpty with value='[]'; omitting it
    # succeeded and view-filtered readback excluded every empty note.
    remote=ViewRemote()
    remote.client.fields=lambda key:{'你的备注':{'field_id':'note','type':1},'批次':{'field_id':'batch','type':1}}
    remote.client.retained_notes_view('monthly',visible_fields={'你的备注'})
    view=next(iter(remote.views.values()))
    condition=view['property']['filter_info']['conditions'][0]
    assert condition['operator']=='isNotEmpty' and 'value' not in condition


def status_adapter(remote, root):
    adapter = UnifiedFinanceFeishuAdapter(None, persistent_state=remote.state, persist_state=lambda state: None, archive_root=root)
    adapter.client = lambda state, checkpoint: remote.client
    return adapter


def test_published_status_unknown_create_recovers_after_adapter_restart_without_plan(tmp_path):
    remote = Remote()
    remote.state['tables'] = {'control_04': {'table_id': 'control_04', 'app_token': 'shadow'}}
    remote.client.fields = lambda key: {}
    remote.client.fixed_view = lambda *args, **kwargs: 'https://local.invalid/status'
    receipt = {'batch_id': 1, 'state': 'published', 'cutoff': '2026-12-03', 'published': True}
    first = status_adapter(remote, tmp_path)
    assert not first._plans
    remote.fail_after = True
    with pytest.raises(TimeoutError): first.finalize_status(receipt)
    calls = len(remote.calls)
    remote.fail_after = False
    second = status_adapter(remote, tmp_path)
    result = second.finalize_status(receipt)
    assert result['verified'] and result['table_id'] == 'control_04'
    assert len(remote.rows) == 1 and len(remote.calls) == calls
    assert next(iter(remote.rows.values()))['fields']['处理结果'] == '新并行结果已复核并发布；旧账未切换'


def test_retiring_row_cannot_delete_note_added_after_first_read_and_note_remains_importable(finance_db_session, monkeypatch):
    db = finance_db_session
    _, batch = prepare(db)
    remote = Remote()
    remote.client.append_records('t', [{'记录编号': f'{batch.id}:input_components:reserve:1',
        '批次': str(batch.id), '金额': 1000, '你的备注': ''}])
    remote.archives.add(str(batch.id))
    first = True
    original = remote.client.records
    def race(key):
        nonlocal first
        snapshot = original(key)
        if first:
            first = False
            remote.rows['r1']['fields']['你的备注'] = 'AI软件订阅'
        return snapshot
    remote.client.records = race
    remote.client.append_records('t', [])
    assert remote.rows['r1']['fields']['你的备注'] == 'AI软件订阅'
    assert not any(path.endswith('batch_delete') for _, path, _ in remote.calls)
    monkeypatch.setattr(notes.catalog, 'get_catalog', lambda: {'tables': [
        {'table_key': 't', 'dataset': 'input_components'}], 'support_tables': []})
    monkeypatch.setattr(notes.catalog, 'can_write_note', lambda key: True)
    report = notes.pull_feishu_notes(db, remote.client, batch_id=batch.id + 1, remote_batch_id=batch.id + 1)
    assert report['retired_imported'] == 1
    assert store.latest_notes(db, 'input_components')['reserve:1']['note'] == 'AI软件订阅'


def test_update_1501_rows_reads_source_table_once_and_adopts_every_response():
    remote = Remote(); count = {'read_calls': 0, 'read_rows': 0}
    remote.client.append_records('t', [row(1, name=str(i)) for i in range(1501)])
    remote.archives.add('1')
    original = remote.client.records
    def counted(key):
        values = original(key)
        count['read_calls'] += 1; count['read_rows'] += len(values)
        return values
    remote.client.records = counted
    remote.client.append_records('t', [row(2, 200, name=str(i)) for i in range(1501)])
    assert count == {'read_calls': 1, 'read_rows': 1501}
    assert len(remote.state['rolling']['t']['rows']) == 1501
    assert all(value['fields']['金额'] == 200 and value['fields']['批次'] == '2' for value in remote.rows.values())
