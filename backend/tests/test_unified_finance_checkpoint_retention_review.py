"""Independent read-only-code review of retention, using temporary checkpoints."""
import copy
import hashlib
import json
from pathlib import Path

import pytest

from app.services.unified_finance_checkpoint import CheckpointStore
from tests.test_unified_finance_checkpoint import setup_store


def read_version(store, manifest):
    def blob(entry):
        raw=(store.shard_directory/entry['file']).read_bytes()
        assert hashlib.sha256(raw).hexdigest()==entry['sha256']
        return json.loads(raw)
    value=blob(manifest['metadata'])
    if manifest['has_rolling']:
        value['rolling']={}
        for key,entry in manifest['rolling'].items():
            part=blob(entry);assert part['key']==key
            value['rolling'][key]=part['value']
    return value


def generations(tmp_path):
    store,value=setup_store(tmp_path)
    old={}
    for generation in (1,2):
        value['rolling']['t']['rows']['a']['signature']=str(generation)
        value['operations']['legacy']={'state':'unknown','table':'t','identities':['1:old']}
        value['current_views']={'t:当前核对':{'view_id':'v'+str(generation)}}
        store.save(value,dirty_table='t');store.compact(verified=True)
        old[generation]=(copy.deepcopy(value),copy.deepcopy(store._manifest))
    value['rolling']['t']['rows']['a']['signature']='unverified-intermediate'
    store.save(value,dirty_table='t')
    old[3]=(copy.deepcopy(value),copy.deepcopy(store._manifest))
    value['rolling']['t']['pending']={'kind':'update','items':[{'record_id':'a','logical_id':'a',
        'after':{'金额':None,'详情':'原值不能丢','记录编号':'4:a','批次':'4'},'batch_id':'4'}]}
    store.save(value,dirty_table='t')
    return store,value,old


def test_current_full_pending_and_two_verified_logical_versions_survive(tmp_path):
    store,value,old=generations(tmp_path)
    proof=store.compact()
    assert proof['deleted_files']>=1
    assert CheckpointStore(store.legacy_path).load()==value
    for generation in (1,2):
        expected,manifest=old[generation]
        assert read_version(store,manifest)==expected
    assert not (store.shard_directory/old[3][1]['rolling']['t']['file']).exists()


def test_archive_sqlite_legacy_unknown_files_and_pending_temporary_files_are_byte_identical(tmp_path):
    store,_,_=generations(tmp_path)
    archive=tmp_path/'archives';archive.mkdir()
    protected=[archive/'4.json.gz',tmp_path/'shadow.sqlite',tmp_path/'shadow.sqlite-wal',
        tmp_path/'shadow.sqlite-shm',store.shard_directory/'human-note.json',
        store.shard_directory/'.pending-user-evidence.tmp',store.shard_directory/'rolling-manual.json']
    for index,path in enumerate(protected):path.write_bytes(('original-'+str(index)).encode())
    protected += [store.legacy_path,store.intent_path,store.marker_path]
    before={p:p.read_bytes() for p in protected}
    store.compact()
    assert before=={p:p.read_bytes() for p in protected}


@pytest.mark.parametrize('kind',['rolling','metadata'])
def test_hash_shaped_unknown_file_is_not_proof_of_owned_cache(tmp_path,kind):
    store,_,_=generations(tmp_path)
    unknown=store.shard_directory/(kind+'-'+'0'*64+'.json')
    unknown.write_bytes(b'user supplied unknown file, do not remove')
    before=unknown.read_bytes()
    store.compact()
    assert unknown.is_file() and unknown.read_bytes()==before


@pytest.mark.parametrize('kind,foreign',[
    ('rolling',[]),
    ('rolling',{'key':123,'value':{'rows':{}}}),
    ('rolling',{'key':'user','value':{'rows':{}},'human_extra':'preserve'}),
    ('metadata',{'tables':{},'private_note':'not program metadata'}),
])
def test_valid_hash_does_not_make_foreign_json_a_recognized_cache(tmp_path,kind,foreign):
    store,_,_=generations(tmp_path)
    raw=json.dumps(foreign,ensure_ascii=False).encode('utf-8')
    checksum=hashlib.sha256(raw).hexdigest()
    unknown=store.shard_directory/(kind+'-'+checksum+'.json')
    unknown.write_bytes(raw)
    proof=store.compact()
    assert unknown.read_bytes()==raw
    assert proof['ignored_unrecognized_files']>=1


@pytest.mark.parametrize('broken',['missing_previous_shard','corrupt_recent_manifest'])
def test_any_retained_reference_failure_stops_before_deleting_orphans(tmp_path,broken):
    store,_,old=generations(tmp_path)
    if broken=='missing_previous_shard':
        (store.shard_directory/old[1][1]['rolling']['t']['file']).unlink()
    else:
        recent=tmp_path/'bootstrap.verified.manifest.json'
        manifest=json.loads(recent.read_text());manifest['revision']+=999
        recent.write_text(json.dumps(manifest),encoding='utf-8')
    before={p.name:p.read_bytes() for p in store.shard_directory.iterdir()}
    with pytest.raises(ValueError,match='checkpoint_'):store.compact()
    assert before=={p.name:p.read_bytes() for p in store.shard_directory.iterdir()}


def test_interruption_after_one_orphan_deletion_keeps_all_recoverable_versions(tmp_path,monkeypatch):
    store,value,old=generations(tmp_path)
    original=Path.unlink;deleted=[]
    def stop_after_one(path,*args,**kwargs):
        original(path,*args,**kwargs)
        if path.parent==store.shard_directory:
            deleted.append(path.name);raise OSError('simulated cleanup interruption')
    monkeypatch.setattr(Path,'unlink',stop_after_one)
    with pytest.raises(OSError):store.compact()
    assert len(deleted)==1 and CheckpointStore(store.legacy_path).load()==value
    for generation in (1,2):assert read_version(store,old[generation][1])==old[generation][0]


@pytest.mark.parametrize('after',[False,True])
def test_verified_rotation_interruption_never_deletes_recoverable_shards(tmp_path,monkeypatch,after):
    import app.services.unified_finance_checkpoint as module
    store,value,old=generations(tmp_path)
    before={p.name:p.read_bytes() for p in store.shard_directory.iterdir()}
    target=tmp_path/'bootstrap.verified.manifest.json';replace=module.os.replace
    def interrupt(source,destination):
        if Path(destination)==target:
            if after:replace(source,destination)
            raise OSError('interrupted verified manifest promotion')
        replace(source,destination)
    monkeypatch.setattr(module.os,'replace',interrupt)
    with pytest.raises(OSError):store.compact(verified=True)
    assert before=={p.name:p.read_bytes() for p in store.shard_directory.iterdir()}
    assert CheckpointStore(store.legacy_path).load()==value
    for generation in (1,2):assert read_version(store,old[generation][1])==old[generation][0]


def test_candidate_that_resolves_outside_checkpoint_directory_is_untouched(tmp_path,monkeypatch):
    store,_,old=generations(tmp_path)
    candidate=store.shard_directory/old[3][1]['rolling']['t']['file']
    outside=tmp_path/'unrelated.json';outside.write_bytes(b'outside original')
    original=Path.resolve
    def redirect(path,*args,**kwargs):
        return outside if path==candidate else original(path,*args,**kwargs)
    monkeypatch.setattr(Path,'resolve',redirect)
    store.compact()
    assert candidate.is_file() and outside.read_bytes()==b'outside original'
