"""Incremental current rows retain real archive provenance and human notes."""
from copy import deepcopy

import pytest

from tests.test_unified_finance_rolling import Remote, row
from tests.test_unified_finance_sharded_adapter import (
    MemoryRollingFeishu, prepare, execute, source_for, forced_partitions,
)


def working(remote, batch):
    remote.client.working_set = True
    remote.client.write_batch_id = batch
    remote.state['incremental_working_set_v1'] = {'version': 1}


def test_unchanged_new_batch_writes_nothing_and_one_changed_row_writes_once():
    r = Remote(); working(r, 1)
    values = [row('current', i, str(i)) for i in range(1200)]
    r.client.append_records('t', values)
    r.rows['r1']['fields']['你的备注'] = '人工填写'
    r.archives.add('1'); working(r, 2); r.calls.clear()
    r.client.append_records('t', values)
    assert r.calls == []
    values[0]['金额'] = 999
    r.client.append_records('t', values)
    assert len(r.calls) == 1
    assert r.calls[0][2]['json']['records'] == [{'record_id': 'r1', 'fields': {'金额': 999}}]
    assert r.rows['r1']['fields']['你的备注'] == '人工填写'
    assert r.state['rolling']['t']['rows']['0']['batch_id'] == '2'
    assert r.state['rolling']['t']['rows']['1']['batch_id'] == '1'


def test_retire_and_restore_keep_record_note_and_require_real_archives():
    r = Remote(); working(r, 1)
    r.client.append_records('t', [row('current')])
    r.rows['r1']['fields']['你的备注'] = '继续保留'
    working(r, 2)
    with pytest.raises(ValueError, match='archive_missing'):
        r.client.append_records('t', [])
    r.archives.add('1'); r.client.append_records('t', [])
    assert r.rows['r1']['fields']['批次'] == 'retired'
    assert r.state['rolling']['t']['rows']['one']['retired']
    assert r.state['rolling']['t']['rows']['one']['batch_id'] == '1'
    r.calls.clear(); r.client.append_records('t', [])
    assert r.calls == []
    r.archives.add('2'); working(r, 3)
    r.client.append_records('t', [row('current')])
    owner = r.state['rolling']['t']['rows']['one']
    assert not owner.get('retired') and owner['batch_id'] == '3'
    assert r.rows['r1']['fields']['你的备注'] == '继续保留'
    assert r.rows['r1']['fields']['批次'] == 'current'
    assert len(r.rows) == 1


@pytest.mark.parametrize('operation', ['create', 'update', 'retire'])
def test_unknown_write_is_read_back_without_repeating(operation):
    r = Remote(); working(r, 1)
    if operation != 'create':
        r.client.append_records('t', [row('current')]); r.archives.add('1')
        working(r, 2)
    values = [] if operation == 'retire' else [row('current', 200)]
    r.fail_after = True
    with pytest.raises(TimeoutError):
        r.client.append_records('t', values)
    calls = len(r.calls); r.fail_after = False
    r.client.append_records('t', values)
    assert len(r.calls) == calls
    assert r.state['rolling']['t']['pending'] is None
    assert len(r.rows) == 1


def test_legacy_migration_requires_archive_preserves_note_and_then_skips():
    r = Remote(); r.client.append_records('t', [row(7)])
    r.rows['r1']['fields']['你的备注'] = '旧版备注'
    working(r, 8)
    with pytest.raises(ValueError, match='archive_missing'):
        r.client.append_records('t', [row('current')])
    r.archives.add('7'); r.client.append_records('t', [row('current')])
    assert r.rows['r1']['fields']['你的备注'] == '旧版备注'
    assert r.state['rolling']['t']['rows']['one']['record_batch_id'] == 'current'
    working(r, 9); r.calls.clear()
    r.client.append_records('t', [row('current')])
    assert r.calls == []


def test_incremental_adapter_restart_partitions_retirement_and_readback(monkeypatch):
    forced_partitions(monkeypatch, {'calculation_01': 2, 'expenses': 2})
    client = MemoryRollingFeishu({'incremental_working_set_v1': {'version': 1}})
    bindings = []; source = source_for()
    adapter, result, batch, plan = prepare(client, source, 1, bindings)
    assert plan['calc'].batch == 'current'
    execute(client, adapter, source, result, batch, plan)
    physical, record = client.find_record('expenses', 'components:c0')
    record['fields']['你的备注'] = '留存备注'
    original_id = record['record_id']
    client = MemoryRollingFeishu(deepcopy(client.state), client.remote)
    adapter, result, batch, plan = prepare(client, source, 2, bindings)
    unchanged_tables = {client.state['tables'][key]['table_id']
                        for key in client.state['rolling']
                        if key.startswith('calculation_') or key.startswith('expenses')}
    writes = []
    original_request = client.remote.request
    def tracked(method, path, **kwargs):
        if method == 'POST' and any('/tables/' + key + '/records/' in path for key in unchanged_tables):
            writes.append(path)
        return original_request(method, path, **kwargs)
    client.remote.request = tracked
    execute(client, adapter, source, result, batch, plan)
    assert writes == []
    assert client.find_record('expenses', 'components:c0')[1]['record_id'] == original_id
    source = source_for((1, 2, 3, 4))
    adapter, result, batch, plan = prepare(client, source, 3, bindings)
    execute(client, adapter, source, result, batch, plan)
    _, retained = client.find_record('expenses', 'components:c0')
    assert retained['fields']['批次'] == 'retired'
    assert retained['fields']['你的备注'] == '留存备注'
    assert retained['record_id'] == original_id
    assert 'retained_notes_url' in bindings[-1]['expenses']['parts'][0]


@pytest.mark.parametrize('stamp,retired', [('current', False), ('retired', True)])
def test_note_pull_uses_real_source_batch_for_current_and_retired_rows(
        finance_db_session, monkeypatch, stamp, retired):
    from tests.test_unified_finance_notes import fixture_catalog, prepare as prepare_note, Client
    from app.services import unified_finance_notes as notes, unified_finance_store as store
    fixture_catalog(monkeypatch)
    db = finance_db_session
    _, original = prepare_note(db)
    client = Client('AI软件订阅')
    client.state = {'tables': {'review': {}}, 'rolling': {'review': {'rows': {
        'input_components:reserve:1': {'record_id': 'r1', 'batch_id': original.id,
            'record_batch_id': stamp, 'retired': retired}}}}}
    client.records = lambda table: [{'record_id': 'r1', 'fields': {
        '记录编号': stamp + ':input_components:reserve:1', '批次': stamp, '你的备注': client.text}}]
    receipt = notes.pull_feishu_notes(db, client, batch_id=999, remote_batch_id=999)
    assert receipt['imported'] == 1 and not receipt['conflicts'] and not receipt['source_missing']
    assert receipt['retired_imported'] == int(retired)
    assert store.latest_notes(db, 'input_components')['reserve:1']['note'] == 'AI软件订阅'


def test_tampered_unchanged_row_blocks_whole_update():
    r = Remote(); working(r, 1)
    values = [row('current', name='a'), row('current', name='b')]
    r.client.append_records('t', values); r.archives.add('1'); working(r, 2)
    r.rows['r2']['fields']['金额'] = 999
    values[0]['金额'] = 200; r.calls.clear()
    with pytest.raises(ValueError, match='controlled_value_changed'):
        r.client.append_records('t', values)
    assert r.calls == [] and r.rows['r1']['fields']['金额'] == 100
