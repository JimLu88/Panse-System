"""Independent crash/readback review; synthetic remotes and temporary files only."""
import copy
import json

import pytest

from app.services.unified_finance_checkpoint import CheckpointStore
from app.services.unified_finance_adapter import UnifiedFinanceFeishuAdapter
from app.services.unified_finance_rolling import ownership


def fresh_store(tmp_path):
    path = tmp_path / 'bootstrap.json'
    original = {'bases': {'calculation': {'app_token': 'audit'}},
        'tables': {k: {'app_token': 'audit', 'table_id': k} for k in ('a', 'b')},
        'operations': {}, 'rolling': {k: {'rows': {}, 'pending': None} for k in ('a', 'b')}}
    path.write_text(json.dumps(original), encoding='utf-8')
    store = CheckpointStore(path)
    return store, store.load()


def row(batch, identity, amount):
    return {'记录编号': f'{batch}:{identity}', '批次': str(batch), '金额': amount, '你的备注': ''}


class Remote:
    def __init__(self, path):
        self.path = path; self.rows = {'a': {}, 'b': {}}; self.calls = []
        self.partial = False; self.after = False
    def request(self, method, path, **kwargs):
        key = path.split('/tables/')[1].split('/')[0]
        pending = CheckpointStore(self.path).load()['rolling'][key]['pending']
        assert pending is not None, 'remote write preceded durable pending'
        self.calls.append((key, copy.deepcopy(kwargs)))
        output = []
        for index, item in enumerate(kwargs['json']['records']):
            if self.partial and index > 0:
                raise TimeoutError('partial response unknown')
            if path.endswith('/batch_create'):
                record_id = key + str(len(self.rows[key]) + 1)
                self.rows[key][record_id] = {'record_id': record_id, 'fields': copy.deepcopy(item['fields'])}
            else:
                record_id = item['record_id']
                self.rows[key][record_id]['fields'].update(copy.deepcopy(item['fields']))
            output.append(copy.deepcopy(self.rows[key][record_id]))
        if self.after:
            raise TimeoutError('write done but response unknown')
        return {'records': output}


def client_for(tmp_path, store, remote, *, callback=None):
    markers = []; summaries = []
    def persist(value, *, dirty_table=None):
        markers.append(dirty_table)
        return store.save(value, dirty_table=dirty_table)
    adapter = UnifiedFinanceFeishuAdapter(None, persistent_state=store.workspace,
        persist_state=persist, archive_root=tmp_path, partitioned_checkpoint=True)
    client = adapter.client({}, callback or summaries.append)
    client.records = lambda key: copy.deepcopy(list(remote.rows[key].values()))
    client.request = remote.request
    client.archive_check = lambda batch: None  # Archive correctness is independently tested elsewhere.
    return client, markers, summaries


def reload_client(tmp_path, path, remote):
    store = CheckpointStore(path); store.load()
    return store, client_for(tmp_path, store, remote)


def test_initial_commit_before_marker_then_missing_manifest_must_not_fall_back(tmp_path, monkeypatch):
    store, value = fresh_store(tmp_path)
    value['rolling']['a']['pending'] = {'kind': 'create', 'items': [{'after': row(1, 'one', 10)}]}
    def crash():
        raise SystemExit('crash before migration marker')
    monkeypatch.setattr(store, '_ensure_marker', crash)
    with pytest.raises(SystemExit):
        store.save(value, dirty_table='a')
    assert store.manifest_path.exists() and not store.marker_path.exists()
    assert CheckpointStore(store.legacy_path).load()['rolling']['a']['pending'] is not None
    store.manifest_path.unlink()
    with pytest.raises(ValueError, match='checkpoint_'):
        CheckpointStore(store.legacy_path).load()


def test_pre_migration_stale_instance_cannot_bypass_committed_missing_manifest(tmp_path):
    stale, old = fresh_store(tmp_path)
    current = CheckpointStore(stale.legacy_path); latest = current.load()
    latest['rolling']['a']['pending'] = {'kind': 'create', 'items': [{'after': row(1, 'one', 10)}]}
    current.save(latest, dirty_table='a')
    current.manifest_path.unlink()
    old['status'] = 'stale instance'
    with pytest.raises(ValueError, match='checkpoint_'):
        stale.save(old)


@pytest.mark.parametrize('phase', ['create', 'update'])
def test_partial_success_remains_pending_without_replay_until_full_original_readback(tmp_path, phase):
    store, value = fresh_store(tmp_path); remote = Remote(store.legacy_path)
    client, _, _ = client_for(tmp_path, store, remote)
    if phase == 'update':
        client.append_records('a', [row(1, 'one', 10), row(1, 'two', 20)])
        for record in remote.rows['a'].values(): record['fields']['你的备注'] = '人工保留'
    remote.partial = True
    wanted = [row(2, 'one', 11), row(2, 'two', 22)]
    with pytest.raises(TimeoutError):
        client.append_records('a', wanted)
    calls = len(remote.calls)
    recovered, (client, _, _) = reload_client(tmp_path, store.legacy_path, remote)
    with pytest.raises(ValueError, match='unknown_readback_required'):
        client.append_records('a', wanted)
    assert len(remote.calls) == calls
    pending = CheckpointStore(store.legacy_path).load()['rolling']['a']['pending']
    assert len(pending['items']) == 2
    item = pending['items'][1]
    if phase == 'create':
        remote.rows['a']['a2'] = {'record_id': 'a2', 'fields': copy.deepcopy(item['after'])}
    else:
        remote.rows['a']['a2']['fields'].update(copy.deepcopy(item['after']))
    recovered, (client, _, _) = reload_client(tmp_path, store.legacy_path, remote)
    client.append_records('a', wanted)
    assert len(remote.calls) == calls
    durable = CheckpointStore(store.legacy_path).load()['rolling']['a']
    assert durable['pending'] is None and len(durable['rows']) == 2
    if phase == 'update': assert all(r['fields']['你的备注'] == '人工保留' for r in remote.rows['a'].values())


def test_pending_commit_is_durable_even_when_sql_summary_checkpoint_fails_before_send(tmp_path):
    store, value = fresh_store(tmp_path); remote = Remote(store.legacy_path)
    def fail(_): raise OSError('SQLite summary unavailable')
    client, _, _ = client_for(tmp_path, store, remote, callback=fail)
    with pytest.raises(OSError): client.append_records('a', [row(1, 'one', 10)])
    assert not remote.calls
    assert CheckpointStore(store.legacy_path).load()['rolling']['a']['pending'] is not None
    recovered, (client, _, _) = reload_client(tmp_path, store.legacy_path, remote)
    with pytest.raises(ValueError, match='unknown_readback_required'):
        client.append_records('a', [row(2, 'one', 20)])
    assert not remote.calls


def test_all_rolling_mutation_paths_mark_only_the_changed_partition(tmp_path):
    store, value = fresh_store(tmp_path); remote = Remote(store.legacy_path)
    client, markers, _ = client_for(tmp_path, store, remote)
    store.save(value); other = copy.deepcopy(store._manifest['rolling']['b'])
    client.append_records('a', [row(1, 'one', 10)])
    assert markers == ['a', 'a']
    markers.clear(); client.append_records('a', [row(2, 'one', 20)])
    assert markers == ['a', 'a']
    markers.clear(); client.append_records('a', [])
    assert markers == ['a']
    assert CheckpointStore(store.legacy_path).load()['rolling']['a']['rows']['one']['retired']
    value['operations']['legacy'] = {'state': 'unknown', 'table': 'a', 'identities': ['2:one']}
    store.save(value); markers.clear()
    client.append_records('a', [row(2, 'one', 20)])
    assert markers == ['a']
    durable = CheckpointStore(store.legacy_path).load()
    assert durable['operations']['legacy']['state'] == 'reconciled'
    assert store._manifest['rolling']['b'] == other


def test_historical_pending_delete_recovery_marks_partition_without_sending_delete(tmp_path):
    store, value = fresh_store(tmp_path); remote = Remote(store.legacy_path)
    client, markers, _ = client_for(tmp_path, store, remote)
    client.append_records('a', [row(1, 'one', 10)])
    value['rolling']['a']['pending'] = {'kind': 'delete', 'items': [
        {'logical_id': 'one', 'record_id': 'a1', 'batch_id': '1'}]}
    store.save(value, dirty_table='a')
    remote.rows['a'].clear()  # Simulated completion of an old journal, not a new delete.
    calls = len(remote.calls)
    restored, (client, markers, _) = reload_client(tmp_path, store.legacy_path, remote)
    client.append_records('a', [])
    assert markers == ['a'] and len(remote.calls) == calls
    assert CheckpointStore(store.legacy_path).load()['rolling']['a'] == {'rows': {}, 'pending': None}


@pytest.mark.parametrize('change', ['duplicate', 'amount'])
def test_unknown_create_never_adopts_ambiguous_or_changed_remote_values(tmp_path, change):
    store, value = fresh_store(tmp_path); remote = Remote(store.legacy_path)
    client, _, _ = client_for(tmp_path, store, remote)
    remote.after = True
    with pytest.raises(TimeoutError): client.append_records('a', [row(1, 'one', 10)])
    if change == 'duplicate':
        remote.rows['a']['second'] = {'record_id': 'second', 'fields': copy.deepcopy(remote.rows['a']['a1']['fields'])}
    else:
        remote.rows['a']['a1']['fields']['金额'] = 11
    calls = len(remote.calls)
    restored, (client, _, _) = reload_client(tmp_path, store.legacy_path, remote)
    with pytest.raises(ValueError, match='unknown_readback_required'):
        client.append_records('a', [row(1, 'one', 10)])
    assert len(remote.calls) == calls
    assert CheckpointStore(store.legacy_path).load()['rolling']['a']['pending'] is not None


@pytest.mark.parametrize('part', ['metadata', 'rolling'])
def test_corrupt_committed_shard_never_uses_readable_legacy_backup(tmp_path, part):
    store, value = fresh_store(tmp_path); store.save(value)
    entry = store._manifest['metadata'] if part == 'metadata' else store._manifest['rolling']['a']
    (store.shard_directory / entry['file']).write_bytes(b'{}')
    assert json.loads(store.legacy_path.read_text())['rolling']['a']['pending'] is None
    with pytest.raises(ValueError, match='checkpoint_shard_hash_mismatch'):
        CheckpointStore(store.legacy_path).load()


def test_exact_old_mode_survives_readonly_load_and_metadata_only_migration(tmp_path):
    store, value = fresh_store(tmp_path)
    original = json.loads(store.legacy_path.read_text()); original.pop('rolling')
    store.legacy_path.write_text(json.dumps(original), encoding='utf-8')
    store = CheckpointStore(store.legacy_path); loaded = store.load()
    assert loaded == original and 'rolling' not in loaded
    assert not store.manifest_path.exists()
    store.save(loaded)
    assert CheckpointStore(store.legacy_path).load() == original
