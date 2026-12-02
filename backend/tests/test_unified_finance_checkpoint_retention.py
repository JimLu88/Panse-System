"""Cache retention must preserve pending writes and complete financial archives."""
import copy
import json

import pytest

from app.services.unified_finance_checkpoint import CheckpointStore
from tests.test_unified_finance_checkpoint import setup_store


def test_compaction_retains_current_pending_and_two_verified_checkpoints(tmp_path):
    store,value=setup_store(tmp_path)
    legacy=store.legacy_path.read_bytes()
    for generation in range(3):
        value['rolling']['t']['rows']['a']['signature']=str(generation)
        store.save(value,dirty_table='t')
        store.compact(verified=True)
    previous=json.loads((tmp_path/'bootstrap.previous-verified.manifest.json').read_text())
    current_verified=json.loads((tmp_path/'bootstrap.verified.manifest.json').read_text())
    value['rolling']['t']['pending']={'kind':'create','items':[{'logical_id':'new','after':{'金额':1}}]}
    store.save(value,dirty_table='t')
    old_shard=store._manifest['rolling']['t']['file']
    value['rolling']['t']['pending']['items'][0]['after']['金额']=2
    store.save(value,dirty_table='t')
    proof=store.compact()
    assert proof['deleted_files']>0 and not (store.shard_directory/old_shard).exists()
    assert CheckpointStore(store.legacy_path).load()==value
    for manifest in (previous,current_verified):
        for entry in [manifest['metadata'],*manifest['rolling'].values()]:
            assert (store.shard_directory/entry['file']).is_file()
    assert store.legacy_path.read_bytes()==legacy


def test_only_unreferenced_named_cache_files_are_removed(tmp_path):
    store,value=setup_store(tmp_path);store.save(value)
    archive=tmp_path/'archives';archive.mkdir()
    files=[archive/'2.json.gz',tmp_path/'shadow.sqlite',store.shard_directory/'human-notes.json',
           store.shard_directory/'metadata-not-a-hash.json']
    for p in files:p.write_bytes(b'keep-exactly')
    for i in range(4):
        value['rolling']['t']['pending']={'kind':'update','items':[{'version':i}]}
        store.save(value,dirty_table='t')
    proof=store.compact()
    assert proof['deleted_files']>=4 and proof['archives_unchanged']
    assert all(p.read_bytes()==b'keep-exactly' for p in files)
    assert CheckpointStore(store.legacy_path).load()==value


def test_corrupt_reference_stops_before_any_deletion(tmp_path):
    store,value=setup_store(tmp_path);store.save(value);store.compact(verified=True)
    historical=store._manifest['rolling']['t']['file']
    value['rolling']['t']['rows']['a']['signature']='next'
    store.save(value,dirty_table='t')
    (store.shard_directory/historical).write_text('broken')
    before={p.name:p.read_bytes() for p in store.shard_directory.iterdir()}
    with pytest.raises(ValueError,match='checkpoint_shard_hash_mismatch'):store.compact()
    assert before=={p.name:p.read_bytes() for p in store.shard_directory.iterdir()}


def test_retention_keeps_identical_verified_run_from_rotating_previous(tmp_path):
    store,value=setup_store(tmp_path);store.save(value);store.compact(verified=True)
    assert not (tmp_path/'bootstrap.previous-verified.manifest.json').exists()
    first=(tmp_path/'bootstrap.verified.manifest.json').read_bytes()
    assert store.compact(verified=True)['deleted_files']==0
    assert (tmp_path/'bootstrap.verified.manifest.json').read_bytes()==first
    assert not (tmp_path/'bootstrap.previous-verified.manifest.json').exists()


def test_legacy_read_only_compaction_does_not_migrate_or_delete(tmp_path):
    store,value=setup_store(tmp_path)
    before=store.legacy_path.read_bytes()
    assert store.compact()=={'state':'not_partitioned','deleted_files':0,'deleted_bytes':0}
    assert store.legacy_path.read_bytes()==before and not store.manifest_path.exists()
