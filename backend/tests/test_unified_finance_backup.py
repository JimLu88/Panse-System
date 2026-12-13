"""Exercise real SQLite/WAL, committed checkpoint files and safe restore."""
from datetime import datetime
import json
from pathlib import Path
import sqlite3

import pytest

from app.cli import unified_finance_backup as backup
from app.services.unified_finance_checkpoint import CheckpointStore
from app.services.unified_finance_rolling import archive_batch


@pytest.fixture
def state(tmp_path):
    root = tmp_path/'source'; root.mkdir()
    (root/'activation.json').write_text(json.dumps({'tenant':'panse', 'mode':'shadow', 'legacy_switch':False, 'enabled':True}))
    (root/'fixed-cost-rules.json').write_text('{"rent":333333}')
    with sqlite3.connect(root/'shadow.sqlite') as db:
        db.execute('PRAGMA journal_mode=WAL')
        db.execute('CREATE TABLE unified_finance_notes(id INTEGER PRIMARY KEY,note TEXT)')
        db.execute("INSERT INTO unified_finance_notes VALUES(1,'真实备注')")
    with sqlite3.connect(root/'triggers.sqlite') as db:
        db.execute('CREATE TABLE trigger_queue(id INTEGER PRIMARY KEY,payload TEXT)')
        db.execute('INSERT INTO trigger_queue VALUES(1,?)', ('{"revision":1}',))
    proof = archive_batch(root, 1, {'snapshot':{'测试':None}, 'result':{'cost':333333}})
    (root/'bootstrap.json').write_text(json.dumps({'tables':{}, 'archives':{'1':proof},
        'rolling':{'t':{'rows':{'r':{'record_id':'rec1','batch_id':1}},'pending':None}}}),encoding='utf-8')
    checkpoint = CheckpointStore(root/'bootstrap.json')
    workspace = checkpoint.load(); checkpoint.save(workspace)
    checkpoint.compact(verified=True)
    workspace['tables']['t'] = {'table_id':'tbl1'}; checkpoint.save(workspace)
    checkpoint.compact(verified=True)
    return root


def test_full_backup_restore_preserves_notes_rules_archives_and_disables_execution(state, tmp_path):
    before = (state/'activation.json').read_bytes()
    result = backup.create_backup(state, tmp_path/'backups')
    manifest = backup.verify_backup(result['path'])
    assert manifest['sqlite_method']=='online-backup-with-separate-writer-freeze'
    assert 'bootstrap.verified.manifest.json' in manifest['files']
    recovered = backup.restore_backup(result['path'], tmp_path/'recovered')
    assert recovered['automatic_execution_enabled'] is False
    root = tmp_path/'recovered'
    assert json.loads((root/'activation.json').read_text())['enabled'] is False
    with sqlite3.connect(root/'shadow.sqlite') as db:
        assert db.execute('SELECT note FROM unified_finance_notes').fetchone()==('真实备注',)
    assert CheckpointStore(root/'bootstrap.json').load()['tables']['t']['table_id']=='tbl1'
    assert (root/'archives/1.json.gz').read_bytes()==(state/'archives/1.json.gz').read_bytes()
    assert len(list(root.glob('trigger-event-restore-*.json')))==1
    assert (state/'activation.json').read_bytes()==before


def test_wal_commit_is_backed_up_and_pending_transaction_is_not(state, tmp_path):
    writer=sqlite3.connect(state/'shadow.sqlite')
    writer.execute("INSERT INTO unified_finance_notes VALUES(2,'WAL已提交')");writer.commit()
    assert (state/'shadow.sqlite-wal').exists()
    result=backup.create_backup(state,tmp_path/'backup')
    with sqlite3.connect(Path(result['path'])/'state/shadow.sqlite') as db:
        assert db.execute('SELECT COUNT(*) FROM unified_finance_notes').fetchone()[0]==2
    writer.execute("INSERT INTO unified_finance_notes VALUES(3,'未提交')")
    with pytest.raises(sqlite3.OperationalError,match='locked'):
        backup.create_backup(state,tmp_path/'backup')
    writer.rollback();writer.close()
    assert backup.verify_backup(result['path'])['backup_id']==result['backup_id']


def test_rejected_create_recovery_evidence_survives_backup_restore(state,tmp_path):
    directory=state/'rejected-creates';directory.mkdir()
    proof=directory/'foundation_17-batch10.json'
    proof.write_text(json.dumps({'error_code':1254130,'found_count':0,
        'pending':{'kind':'create','items':[{'logical_id':'price:1','after':{'详情':'完整原写入'}}]}},ensure_ascii=False),encoding='utf-8')
    result=backup.create_backup(state,tmp_path/'backup')
    manifest=backup.verify_backup(result['path'])
    assert 'rejected-creates/foundation_17-batch10.json' in manifest['files']
    backup.restore_backup(result['path'],tmp_path/'restored')
    assert (tmp_path/'restored/rejected-creates'/proof.name).read_bytes()==proof.read_bytes()
    target=Path(result['path'])/'state/rejected-creates'/proof.name
    target.write_text('{}')
    with pytest.raises(ValueError,match='backup_file_hash_mismatch'):
        backup.verify_backup(result['path'])


@pytest.mark.parametrize('which',['bootstrap.lock','trigger-drain.lock','pipeline.lock'])
def test_live_worker_lock_refuses_backup_without_touching_database(state,tmp_path,which):
    before=(state/'shadow.sqlite').read_bytes()
    with backup._lock(state/which):
        with pytest.raises(OSError):backup.create_backup(state,tmp_path/'backups')
    assert (state/'shadow.sqlite').read_bytes()==before


@pytest.mark.parametrize('destination',['source','existing','inside_backup'])
def test_restore_never_overwrites_or_merges(state,tmp_path,destination):
    saved=backup.create_backup(state,tmp_path/'backups')
    target={'source':state,'existing':tmp_path,'inside_backup':Path(saved['path'])/'nested'}[destination]
    with pytest.raises(ValueError):backup.restore_backup(saved['path'],target)


def test_corrupt_backup_file_rejected(state,tmp_path):
    saved=backup.create_backup(state,tmp_path/'backups')
    (Path(saved['path'])/'state/fixed-cost-rules.json').write_text('{}')
    with pytest.raises(ValueError,match='backup_file_hash_mismatch'):backup.verify_backup(saved['path'])


def test_valid_gzip_tampering_is_not_blessed_by_new_backup_manifest(state,tmp_path):
    import gzip
    with gzip.open(state/'archives/1.json.gz','wt',encoding='utf-8') as stream:
        json.dump({'schema':'unified-finance-archive.v1','batch_id':1,'result':{'cost':0}},stream,sort_keys=True)
    with pytest.raises(ValueError,match='backup_financial_archive_changed'):
        backup.create_backup(state,tmp_path/'backups')


@pytest.mark.parametrize('name',['../x','/x','C:/x','a\\x','a//x','a/./x','a/../x'])
def test_manifest_paths_cannot_escape(name):
    with pytest.raises(ValueError):backup._relative(name)


def test_missing_retained_checkpoint_cannot_make_a_successful_backup(state,tmp_path):
    manifest=json.loads((state/'bootstrap.previous-verified.manifest.json').read_text())
    (state/'bootstrap.checkpoints'/manifest['metadata']['file']).unlink()
    with pytest.raises((ValueError,FileNotFoundError)):backup.create_backup(state,tmp_path/'backups')


def test_daily_catchup_deduplicates_before_scheduled_time_and_recovers_lost_ack(state,tmp_path):
    output=tmp_path/'backups'; now=datetime(2026,12,3,1,0,tzinfo=backup.ZONE)
    first=backup.daily_tick(state,output,now=now,startup=True)
    assert first['state']=='completed'
    (output/'daily-status.json').unlink()
    recovered=backup.daily_tick(state,output,now=now.replace(hour=4))
    assert recovered['recovered_ack'] is True
    assert len(list(output.glob('2026-12-03__*')))==1


def test_failure_retries_are_bounded_across_restarts(tmp_path):
    calls=[]
    def failed(*args,**kwargs):calls.append(1);raise OSError('disk unavailable')
    output=tmp_path/'backups'
    for hour in (4,5,6,7,8):
        result=backup.daily_tick(tmp_path/'source',output,
            now=datetime(2026,12,3,hour,0,tzinfo=backup.ZONE),startup=True,backup_fn=failed)
    assert result['state']=='needs_attention' and result['attempts']==3 and len(calls)==3


def test_corrupt_recovery_candidate_is_not_adopted_or_an_endless_scan(state,tmp_path):
    output=tmp_path/'backups';output.mkdir()
    rejected=output/'2026-12-03__invalid';rejected.mkdir()
    (rejected/'manifest.json').write_text('{}')
    result=backup.daily_tick(state,output,now=datetime(2026,12,3,4,0,tzinfo=backup.ZONE))
    assert result['state']=='completed' and result['rejected_backup_ids']==[rejected.name]


def test_large_backup_progress_past_old_deadline():
    t = [0]
    watch = backup._copy_watchdog(20 * 1024**3, clock=lambda: t[0])
    for i in range(1, 31):
        t[0] = i * 60
        watch(sqlite3.SQLITE_OK, 31-i, 31)
    watch(sqlite3.SQLITE_DONE, 0, 31)


@pytest.mark.parametrize("status,remaining", [(sqlite3.SQLITE_BUSY, 0),
                                             (sqlite3.SQLITE_OK, 90),
                                             (sqlite3.SQLITE_OK, 99)])
def test_stuck_copy_cannot_reset_idle_limit(status, remaining):
    t = [0]
    watch = backup._copy_watchdog(20 * 1024**3, clock=lambda: t[0])
    t[0] = 10
    watch(sqlite3.SQLITE_OK, 90, 100)
    t[0] = 110
    watch(status, remaining, 100)
    t[0] = 131
    with pytest.raises(TimeoutError, match='sqlite_backup_stalled'):
        watch(status, remaining, 100)


@pytest.mark.parametrize('size,seconds', [(8 * 1024**2, 121), (100 * 1024**3, 3600)])
def test_total_copy_deadline_even_with_progress(size, seconds):
    t = [0]
    watch = backup._copy_watchdog(size, clock=lambda: t[0])
    for elapsed in range(60, seconds + 1, 60):
        t[0] = elapsed
        watch(sqlite3.SQLITE_OK, 4000-elapsed, 4000)
    t[0] = seconds + 1
    with pytest.raises(TimeoutError, match='sqlite_backup_time_limit'):
        watch(sqlite3.SQLITE_OK, 1, 4000)
