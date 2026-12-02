import copy
import json
from pathlib import Path

import pytest

from app.services.unified_finance_checkpoint import CheckpointStore, RECEIPT_SCHEMA
from app.services.unified_finance_adapter import UnifiedFinanceFeishuAdapter
from app.services.unified_finance_rolling import archive_batch
from tests.test_unified_finance_rolling import Remote, row


def setup_store(tmp_path, value=None):
    legacy = tmp_path / 'bootstrap.json'
    value = value or {'tables': {'t': {'app_token': 'app', 'table_id': 'tbl'}},
        'bases': {'calculation': {'app_token': 'app'}}, 'operations': {},
        'rolling': {'t': {'rows': {'a': {'signature': 'one'}}, 'pending': None},
                    'other': {'rows': {'b': {'signature': 'two'}}, 'pending': None}}}
    legacy.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf-8')
    store = CheckpointStore(legacy)
    return store, store.load()


def test_legacy_migration_is_lossless_and_load_remains_read_only(tmp_path):
    store, value = setup_store(tmp_path)
    before = store.legacy_path.read_bytes()
    assert store.exists() and not store.manifest_path.exists() and not store.shard_directory.exists()
    receipt = store.save(value)
    assert receipt['schema'] == RECEIPT_SCHEMA and receipt['revision'] == 1
    assert store.legacy_path.read_bytes() == before
    assert CheckpointStore(store.legacy_path).load() == value
    assert store.save(value) == receipt and store.stats['manifest_writes'] == 1


def test_legacy_without_rolling_remains_nonrolling_until_real_client_initializes(tmp_path):
    original={'bases':{'calculation':{'app_token':'app'}},'tables':{'t':{'app_token':'app','table_id':'tbl'}},'operations':{}}
    store,value=setup_store(tmp_path,original)
    assert value==original and 'rolling' not in value
    first=store.save(value)
    assert store._manifest['has_rolling'] is False
    assert CheckpointStore(store.legacy_path).load()==original
    client,_=persistent_remote(tmp_path,Remote(),store)
    assert 'rolling' in value
    second=store.save(value)
    assert second['workspace_state_hash']!=first['workspace_state_hash']
    assert CheckpointStore(store.legacy_path).load()['rolling']=={}


def test_only_dirty_table_and_metadata_change_the_committed_manifest(tmp_path):
    store, value = setup_store(tmp_path)
    store.save(value)
    old = copy.deepcopy(store._manifest)
    value['rolling']['t']['pending'] = {'kind': 'update', 'items': [{'after': {'金额': 10}}]}
    second = store.save(value, dirty_table='t')
    assert second['revision'] == 2
    assert store._manifest['rolling']['other'] == old['rolling']['other']
    assert store._manifest['metadata'] == old['metadata']
    assert store._manifest['rolling']['t'] != old['rolling']['t']
    value['schema_progress'] = {'verified_tables': 3}
    old = copy.deepcopy(store._manifest)
    store.save(value)
    assert store._manifest['rolling'] == old['rolling']
    assert CheckpointStore(store.legacy_path).load() == value


def test_new_partition_is_captured_even_by_generic_metadata_checkpoint(tmp_path):
    store, value = setup_store(tmp_path)
    store.save(value)
    value['rolling']['new'] = {'rows': {}, 'pending': None}
    store.save(value)
    assert 'new' in CheckpointStore(store.legacy_path).load()['rolling']


@pytest.mark.parametrize('kind', ['missing_shard', 'corrupt_shard', 'manifest_hash', 'missing_manifest', 'changed_legacy'])
def test_corruption_never_falls_back_to_stale_legacy(tmp_path, kind):
    store, value = setup_store(tmp_path)
    store.save(value)
    part = store.shard_directory / store._manifest['rolling']['t']['file']
    if kind == 'missing_shard':
        part.unlink()
    elif kind == 'corrupt_shard':
        part.write_text('{}', encoding='utf-8')
    elif kind == 'manifest_hash':
        bad = copy.deepcopy(store._manifest); bad['revision'] += 1
        store.manifest_path.write_text(json.dumps(bad), encoding='utf-8')
    elif kind == 'missing_manifest':
        store.manifest_path.unlink()
    else:
        store.legacy_path.write_text('{}', encoding='utf-8')
    with pytest.raises(ValueError, match='checkpoint_'):
        CheckpointStore(store.legacy_path).load()


def test_manifest_is_self_sufficient_when_legacy_backup_is_elsewhere(tmp_path):
    store, value = setup_store(tmp_path)
    store.save(value)
    store.legacy_path.rename(tmp_path / 'original-retained.json')
    assert CheckpointStore(store.legacy_path).exists()
    assert CheckpointStore(store.legacy_path).load() == value


def test_stale_store_cannot_overwrite_newer_committed_manifest(tmp_path):
    first, a = setup_store(tmp_path)
    first.save(a)
    second = CheckpointStore(first.legacy_path); b = second.load()
    a['status'] = 'first'; first.save(a)
    b['status'] = 'second'
    with pytest.raises(ValueError, match='checkpoint_stale_writer'):
        second.save(b)
    assert CheckpointStore(first.legacy_path).load()['status'] == 'first'


@pytest.mark.parametrize('initial', [True, False])
def test_crash_before_manifest_commit_retains_entire_previous_state(tmp_path, monkeypatch, initial):
    store, value = setup_store(tmp_path)
    if not initial:
        store.save(value)
    previous = copy.deepcopy(value)
    value['rolling']['t']['pending'] = {'kind': 'create', 'items': [{'after': {'金额': 10}}]}
    def fail(*args):
        raise OSError('simulated before manifest commit')
    monkeypatch.setattr(store, '_commit_manifest', fail)
    with pytest.raises(OSError):
        store.save(value, dirty_table='t')
    assert CheckpointStore(store.legacy_path).load() == previous


def test_crash_after_atomic_manifest_replace_loads_complete_new_pending(tmp_path, monkeypatch):
    import app.services.unified_finance_checkpoint as module
    store, value = setup_store(tmp_path); store.save(value)
    value['rolling']['t']['pending'] = {'kind': 'create', 'items': [{'after': {'金额': 10}}]}
    replace = module.os.replace
    def fail_after(source, destination):
        replace(source, destination)
        if Path(destination) == store.manifest_path:
            raise OSError('simulated after replace before caller receipt')
    monkeypatch.setattr(module.os, 'replace', fail_after)
    with pytest.raises(OSError):
        store.save(value, dirty_table='t')
    assert CheckpointStore(store.legacy_path).load() == value


def test_workspace_replacement_invalid_dirty_key_and_table_removal_are_rejected(tmp_path):
    store, value = setup_store(tmp_path); store.save(value)
    with pytest.raises(ValueError, match='workspace_identity_changed'):
        store.save(copy.deepcopy(value))
    with pytest.raises(ValueError, match='dirty_table_invalid'):
        store.save(value, dirty_table='missing')
    value['rolling'].pop('other')
    with pytest.raises(ValueError, match='rolling_table_removal_forbidden'):
        store.save(value)


def persistent_remote(tmp_path, remote, store):
    summaries = []
    adapter = UnifiedFinanceFeishuAdapter(None, persistent_state=store.workspace,
        persist_state=store.save, archive_root=tmp_path, partitioned_checkpoint=True)
    client = adapter.client({}, summaries.append)
    client.records = lambda key: copy.deepcopy(list(remote.rows.values()))
    client.request = remote.request
    return client, summaries


def test_each_pending_is_durable_before_api_and_timeout_recovers_without_replay(tmp_path):
    remote = Remote(); store, value = setup_store(tmp_path, remote.state)
    client, summaries = persistent_remote(tmp_path, remote, store)
    send = remote.request
    def request(method, path, **kwargs):
        durable = CheckpointStore(store.legacy_path).load()
        assert durable['rolling']['t']['pending']['kind'] in {'create', 'update'}
        return send(method, path, **kwargs)
    client.request = request
    client.append_records('t', [row(1)])
    value.setdefault('archives', {})['1'] = archive_batch(tmp_path, 1, {'inputs': {}})
    store.save(value)
    remote.fail_after = True
    with pytest.raises(TimeoutError):
        client.append_records('t', [row(2, 200)])
    assert CheckpointStore(store.legacy_path).load()['rolling']['t']['pending']['items'][0]['after']['金额'] == 200
    count = len(remote.calls); remote.fail_after = False
    resumed = CheckpointStore(store.legacy_path); resumed.load()
    client, recovered = persistent_remote(tmp_path, remote, resumed)
    client.append_records('t', [row(2, 200)])
    assert len(remote.calls) == count
    assert CheckpointStore(store.legacy_path).load()['rolling']['t']['pending'] is None
    assert all(r['workspace_hash_scheme'] == 'partitioned-v1' for r in summaries + recovered)
    assert all('rolling' not in r for r in summaries + recovered)


def test_failed_pending_commit_prevents_external_request(tmp_path, monkeypatch):
    remote = Remote(); store, _ = setup_store(tmp_path, remote.state)
    client, _ = persistent_remote(tmp_path, remote, store)
    def fail(*args):
        raise OSError('disk write unavailable')
    monkeypatch.setattr(store, '_commit_manifest', fail)
    with pytest.raises(OSError):
        client.append_records('t', [row(1)])
    assert not remote.calls


def test_adapter_uses_partition_receipt_without_rehashing_full_workspace(tmp_path, monkeypatch):
    import app.services.unified_finance_adapter as module
    remote = Remote(); store, value = setup_store(tmp_path, remote.state)
    old = module.digest
    def guarded(value_to_hash):
        assert value_to_hash is not value, 'full workspace hash is forbidden in partitioned mode'
        return old(value_to_hash)
    monkeypatch.setattr(module, 'digest', guarded)
    client, summaries = persistent_remote(tmp_path, remote, store)
    client.append_records('t', [row(1)])
    assert summaries[-1]['workspace_state_hash'] == store._manifest['workspace_state_hash']


def test_retired_row_checkpoint_is_also_partitioned_and_keeps_human_note(tmp_path):
    remote = Remote(); store, value = setup_store(tmp_path, remote.state)
    client, _ = persistent_remote(tmp_path, remote, store)
    client.append_records('t', [row(1)])
    remote.rows['r1']['fields']['你的备注'] = '人工说明'
    value.setdefault('archives', {})['1'] = archive_batch(tmp_path, 1, {'inputs': {}})
    store.save(value)
    client.append_records('t', [])
    assert CheckpointStore(store.legacy_path).load()['rolling']['t']['rows']['one']['retired']
    assert remote.rows['r1']['fields']['你的备注'] == '人工说明'


def test_migration_keeps_every_unknown_operation_and_ownership_attribute(tmp_path):
    from app.services.unified_finance_hash import canonical_digest
    original={'bases':{'calculation':{'app_token':'app'}},'tables':{'t':{'app_token':'app','table_id':'tbl'}},
        'operations':{'legacy':{'state':'unknown','table':'t','identities':['1:a']}},
        'archives':{'1':{'path':'archives/1.json.gz','sha256':'kept'}},
        'current_views':{'t:当前核对':{'view_id':'v1','state':'created'}},
        'formula_upgrade_from':'old-version','last_result_batch_id':1,
        'rolling':{'t':{'rows':{'a':{'record_id':'r1','names':['金额'],'numeric':['金额'],
            'signature':'verified','batch_id':'1','retired':True}},
            'pending':{'kind':'update','items':[{'logical_id':'a','record_id':'r1',
                'after':{'金额':None,'详情':'完整原文'},'batch_id':'2'}]}}}}
    store,value=setup_store(tmp_path,original);store.save(value)
    loaded=CheckpointStore(store.legacy_path).load()
    assert loaded==original and canonical_digest(loaded)==canonical_digest(original)


def test_pending_request_that_never_reached_server_is_not_cleared_or_replayed(tmp_path):
    remote=Remote();remote.fail_before=True
    store,_=setup_store(tmp_path,remote.state)
    client,_=persistent_remote(tmp_path,remote,store)
    with pytest.raises(TimeoutError):
        client.append_records('t',[row(1)])
    remote.fail_before=False;count=len(remote.calls)
    restored=CheckpointStore(store.legacy_path);restored.load()
    client,_=persistent_remote(tmp_path,remote,restored)
    with pytest.raises(ValueError,match='rolling_create_unknown_readback_required'):
        client.append_records('t',[row(1)])
    assert len(remote.calls)==count
    assert CheckpointStore(store.legacy_path).load()['rolling']['t']['pending']['kind']=='create'


def test_first_migration_intent_is_durable_before_manifest_replace(tmp_path, monkeypatch):
    import app.services.unified_finance_checkpoint as module
    store,value=setup_store(tmp_path);old=store.legacy_path.read_bytes()
    replace=module.os.replace
    def fail_manifest(source,destination):
        if Path(destination)==store.manifest_path:
            assert store.intent_path.is_file()
            raise OSError('manifest rename unavailable after durable intent')
        replace(source,destination)
    monkeypatch.setattr(module.os,'replace',fail_manifest)
    with pytest.raises(OSError):store.save(value)
    assert store.legacy_path.read_bytes()==old
    with pytest.raises(ValueError,match='checkpoint_'):
        CheckpointStore(store.legacy_path).load()
    with pytest.raises(ValueError,match='checkpoint_'):
        store.save(value)
