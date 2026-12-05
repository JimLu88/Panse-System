from copy import deepcopy
import pytest
from app.services.feishu_client import FeishuError
from app.services.unified_finance_rolling import RollingShadowFeishu
from tests.test_unified_finance_rolling import Remote,row
from tests.test_unified_finance_incremental import working


def rejected(*,code=1254002,applied=False,count=2):
    remote=Remote();working(remote,1)
    remote.client.append_records('t',[row('current',100,str(i)) for i in range(count)])
    remote.archives.add('1');working(remote,2)
    remote.rows['r1']['fields'].update({'你的备注':'同事备注','额外列':'保留'})
    saved=[]
    remote.client.checkpoint=lambda state:saved.append(deepcopy(state))
    original=remote.request
    def reject(method,path,**kwargs):
        if applied:original(method,path,**kwargs)
        raise FeishuError('observed rejection',code=code)
    remote.client.request=reject
    with pytest.raises(FeishuError):remote.client.append_records('t',[])
    remote.client.request=original
    return remote,saved


def test_rejected_labels_recover_once_after_restart_and_keep_all_other_fields():
    r,saved=rejected(count=500)
    assert saved[-1]['rolling']['t']['pending']['retirement_recovery']['attempts']==0
    r.state=deepcopy(saved[-1])
    r.client=RollingShadowFeishu(None,r.state,lambda state:saved.append(deepcopy(state)),archive_check=r.check_archive)
    r.client.records=lambda key:deepcopy(list(r.rows.values()))
    r.client.request=r.request;working(r,3);r.calls.clear()
    r.client.append_records('t',[])
    writes=[c for c in r.calls if c[1].endswith('batch_update')]
    assert len(writes)==1 and len(writes[0][2]['json']['records'])==500
    assert all(set(v['fields'])=={'批次','记录编号'} for v in writes[0][2]['json']['records'])
    assert r.rows['r1']['fields']['你的备注']=='同事备注'
    assert r.rows['r1']['fields']['额外列']=='保留'
    assert all(x['fields']['金额']==100 for x in r.rows.values())
    assert r.state['rolling']['t']['pending'] is None
    assert any((s['rolling']['t']['pending'] or {}).get('retirement_recovery',{}).get('attempts')==1 for s in saved)
    calls=len(r.calls);r.client.append_records('t',[]);assert len(r.calls)==calls


def test_rejected_but_applied_labels_only_adopt_without_resending():
    r,_=rejected(applied=True);r.calls.clear()
    r.client.append_records('t',[])
    assert not r.calls and r.state['rolling']['t']['pending'] is None


@pytest.mark.parametrize('kind',['partial','changed','missing','patch','archive','duplicate'])
def test_partial_or_conflicting_readback_never_retries(kind):
    r,_=rejected();r.calls.clear()
    pending=r.state['rolling']['t']['pending']
    if kind=='partial':r.rows['r1']['fields'].update(pending['items'][0]['after'])
    elif kind=='changed':r.rows['r1']['fields']['金额']=999
    elif kind=='missing':r.rows.pop('r1')
    elif kind=='patch':pending['items'][0]['after']['金额']=200
    elif kind=='archive':r.archives.clear()
    else:r.client.records=lambda key:[*deepcopy(list(r.rows.values())),deepcopy(r.rows['r1'])]
    with pytest.raises(ValueError):r.client.append_records('t',[])
    assert not r.calls
    assert pending['retirement_recovery']['attempts']==0


def test_second_rejection_is_persisted_and_never_third_attempt():
    r,saved=rejected();attempts=[]
    def again(*a,**kw):
        assert saved[-1]['rolling']['t']['pending']['retirement_recovery']['attempts']==1
        attempts.append(1)
        raise FeishuError('still rejected',code=1254002)
    r.client.request=again
    with pytest.raises(FeishuError):r.client.append_records('t',[])
    for _ in range(2):
        with pytest.raises(ValueError,match='requires_review'):r.client.append_records('t',[])
    assert len(attempts)==1


@pytest.mark.parametrize('code',[None,1254290,99991663])
def test_unknown_or_other_errors_keep_original_readback_gate(code):
    r,_=rejected(code=code);r.calls.clear()
    assert 'retirement_recovery' not in r.state['rolling']['t']['pending']
    with pytest.raises(ValueError,match='unknown_readback'):r.client.append_records('t',[])
    assert not r.calls


def test_financial_amount_rejection_never_uses_retirement_recovery():
    r=Remote();working(r,1);r.client.append_records('t',[row('current')]);r.archives.add('1');working(r,2)
    def rejected_update(*a,**kw):raise FeishuError('rejected',code=1254002)
    r.client.request=rejected_update
    with pytest.raises(FeishuError):r.client.append_records('t',[row('current',200)])
    assert 'retirement_recovery' not in r.state['rolling']['t']['pending']


def test_checkpoint_failure_prevents_recovery_write():
    r,_=rejected();r.calls.clear()
    def broken(*a,**kw):raise OSError('disk unavailable')
    r.client.checkpoint=broken
    with pytest.raises(OSError):r.client.append_records('t',[])
    assert not r.calls


def test_recovery_unknown_after_success_adopts_on_next_run_without_retry():
    r,_=rejected();r.fail_after=True
    with pytest.raises(TimeoutError):r.client.append_records('t',[])
    calls=len(r.calls);r.fail_after=False
    r.client.append_records('t',[])
    assert len(r.calls)==calls and r.state['rolling']['t']['pending'] is None


def test_retry_budget_is_on_disk_before_write_and_survives_restart(tmp_path):
    from app.services.unified_finance_checkpoint import CheckpointStore
    from tests.test_unified_finance_checkpoint import setup_store
    r,_=rejected()
    store,r.state=setup_store(tmp_path,r.state);path=store.legacy_path;store.save(r.state)
    def save(state,**kw):return store.save(state,**kw)
    save.supports_dirty_table=True
    r.client=RollingShadowFeishu(None,r.state,save,archive_check=r.check_archive)
    r.client.records=lambda key:deepcopy(list(r.rows.values()))
    def crash(*a,**kw):
        persisted=CheckpointStore(path).load()
        assert persisted['rolling']['t']['pending']['retirement_recovery']['attempts']==1
        raise TimeoutError('request outcome unknown')
    r.client.request=crash
    with pytest.raises(TimeoutError):r.client.append_records('t',[])
    store=CheckpointStore(path);r.state=store.load()
    r.client=RollingShadowFeishu(None,r.state,save,archive_check=r.check_archive)
    r.client.records=lambda key:deepcopy(list(r.rows.values()))
    r.client.request=r.request;working(r,3);r.calls.clear()
    with pytest.raises(ValueError,match='requires_review'):r.client.append_records('t',[])
    assert not r.calls
