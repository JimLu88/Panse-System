from copy import deepcopy
import json

import pytest

from app.services import unified_finance_runtime as runtime
from app.services import unified_finance_inventory as inventory
from tests.test_unified_finance_runtime_review import runtime_env, local_adapter, run_runtime
from tests.test_unified_finance_pipeline import source


def test_history_account_controls_include_previous_year_and_empty_intervening_months():
    snapshot={'months':['2026-02','2027-01'], 'normalized':{
        'orders':[{'month':'2026-02'}], 'cash_events':[{'date':'2025-12-31'},{'date':'2027-01-01'}]}}
    assert runtime.historical_control_months(snapshot,'2026-03-03')==[
        '2025-12','2026-01','2026-02','2026-03']


def test_missing_archive_stays_failed_control_and_does_not_create_opening_values(tmp_path):
    snapshot={'as_of':'2026-02-03','months':['2026-01','2026-02'],'tables':{
        'imported_files':[],'account_balances':[{'account_name':'bank','balance':'123'}]},
        'normalized':{'cash_events':[],'accounts':[{'id':'account:bank'}]}}
    result=runtime.attach_capture_evidence(snapshot,root=tmp_path,as_of='2026-02-03')
    evidence=result['account_control_evidence']
    assert not evidence['all_controls_verified']
    assert len(evidence['controls'])==2 and all(not r['ok'] for r in evidence['controls'])
    assert result['inventory_evidence']=={'schema':inventory.EVIDENCE_SCHEMA}
    assert 'openings' not in result['inventory_evidence']
    assert 'inventory_policy' not in snapshot


def test_inventory_policy_is_persisted_once_with_gaps_and_never_rederived_on_source_changes(tmp_path,monkeypatch):
    calls=[]
    policy={'schema':inventory.POLICY_SCHEMA,'version':'v1','locked':True,'groups':[],
            'exceptions':[{'code':'identity_missing'}]}
    def derive(snapshot):calls.append(snapshot);return deepcopy(policy)
    monkeypatch.setattr(inventory,'derive_policy',derive)
    first=runtime.attach_capture_evidence({'tables':{}},root=tmp_path,as_of='2026-12-03')
    second=runtime.attach_capture_evidence({'tables':{'part_inventory':[{'id':2}]}},root=tmp_path,
        as_of='2026-12-03',allow_policy_creation=False)
    assert len(calls)==1 and first['inventory_policy']==second['inventory_policy']==policy
    assert json.loads((tmp_path/'inventory-policy.json').read_text(encoding='utf-8'))==policy
    (tmp_path/'inventory-policy.json').unlink()
    with pytest.raises(ValueError,match='policy_file_missing'):
        runtime.attach_capture_evidence({'tables':{}},root=tmp_path,as_of='2026-12-03',allow_policy_creation=False)
    assert len(calls)==1


def test_inventory_evidence_is_reread_without_changing_saved_policy(tmp_path):
    first=runtime.attach_capture_evidence({'tables':{}},root=tmp_path,as_of='2026-12-03')
    proof={'schema':inventory.EVIDENCE_SCHEMA,'event_links':[{'source_id':'new-evidence'}]}
    runtime.write_json(tmp_path/'inventory-evidence.json',proof)
    second=runtime.attach_capture_evidence({'tables':{}},root=tmp_path,as_of='2026-12-03',allow_policy_creation=False)
    assert first['inventory_policy']==second['inventory_policy']
    assert second['inventory_evidence']==proof


@pytest.mark.parametrize('filename,argument', [
    ('product-price-lineage-evidence.json', 'product_lineage_evidence'),
    ('cash-direction-evidence.json', 'cash_direction_evidence')])
def test_each_live_and_final_capture_rereads_product_file_and_keeps_account_evidence(runtime_env,monkeypatch,filename,argument):
    env=runtime_env;calls=[];snapshots=[]
    path=env.root/filename
    runtime.write_json(path,{'marker':'first'})
    def capture(**kwargs):
        calls.append(kwargs)
        snapshot=source();snapshot['tables']={};return snapshot
    def run(db,*,capture,**kwargs):
        snapshots.append(capture())
        runtime.write_json(path,{'marker':'changed-before-final-capture'})
        snapshots.append(capture())
        return {'state':'captured'}
    monkeypatch.setattr(runtime,'capture_live',capture)
    monkeypatch.setattr(runtime,'run_daily_shadow',run)
    adapter,_=local_adapter()
    result=run_runtime(env,adapter,as_of='2026-12-03')
    assert result['state']=='captured'
    assert [c[argument]['marker'] for c in calls]==['first','changed-before-final-capture']
    assert all('account_control_evidence' in s for s in snapshots)
    assert snapshots[0]['inventory_policy']==snapshots[1]['inventory_policy']


def test_capture_live_passes_original_product_contract_and_rolls_back(monkeypatch):
    proof={'schema':'test-original-lineage'};calls=[]
    class Source:
        rolled=False
        def __enter__(self):return self
        def __exit__(self,*args):pass
        def rollback(self):self.rolled=True
    session=Source()
    monkeypatch.setattr(runtime,'build_snapshot',lambda **kwargs:calls.append(kwargs) or {})
    runtime.capture_live(as_of='2026-12-03',year=2026,product_lineage_evidence=proof,
        session_factory=lambda **kwargs:session)
    assert calls[0]['product_lineage_evidence'] is proof and session.rolled
