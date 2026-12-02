import copy
import pytest
from app.services.unified_finance_cases import plan_cases,case_key,next_review,reconcile_cases,list_cases

NOW='2026-12-02T19:00:00+08:00'
SNAP={'normalized':{'components':[{'id':'component:a'}]},'scope':{'tenant':'panse'}}
CORRECTED={**SNAP,'normalized':{'components':[{'id':'component:a','actual_cents':100}]}}
ERROR={'id':'missing:component:a:23','code':'missing','source_id':'component:a','message':'缺实际依据','action':'核实原账单','blocking':True}
def result(*rows):return {'datasets':{'exceptions':list(rows)}}
def plan(old,errors,batch,snapshot=SNAP):return plan_cases(old,snapshot,result(*errors),batch_id=batch,observed_at=NOW)


def test_case_identity_survives_error_list_reordering():
    first=plan({},[ERROR],1)
    error={**ERROR,'id':'missing:component:a:0'}
    second=plan(first,[error],2)
    assert list(first['cases'])==list(second['cases'])
    assert second['open_count']==1 and second['cases'][case_key(ERROR)]['review_count']==2
    assert '清零' in second['cases'][case_key(ERROR)]['resolution']


def test_verified_source_correction_closes_and_reappearance_reopens():
    first=plan({},[ERROR],1);second=plan(first,[],2,CORRECTED)
    case=second['cases'][case_key(ERROR)]
    assert case['state']=='resolved' and case['resolution_batch_id']==2
    assert case['next_recheck_at'] is None
    third=plan(second,[ERROR],3)
    assert third['cases'][case_key(ERROR)]['state']=='reopened'
    assert third['cases'][case_key(ERROR)]['first_batch_id']==1


@pytest.mark.parametrize('snapshot,state',[
    ({'normalized':{},'scope':{'tenant':'panse'}},'source_missing'),
    ({**SNAP,'scope':{'tenant':'changed'}},'scope_changed'),
])
def test_disappearing_source_or_scope_change_cannot_close_case(snapshot,state):
    updated=plan(plan({},[ERROR],1),[],2,snapshot)
    assert updated['cases'][case_key(ERROR)]['state']==state
    assert updated['open_count']==1


def test_other_error_on_same_source_keeps_original_case_open():
    updated=plan(plan({},[ERROR],1),[{**ERROR,'code':'new_problem'}],2)
    assert updated['open_count']==2
    assert updated['cases'][case_key(ERROR)]['state']=='open'


def test_old_batch_rejected_and_same_batch_idempotent():
    first=plan({},[ERROR],2)
    assert plan(first,[],2)==first
    with pytest.raises(ValueError,match='late_case_batch'):
        plan(first,[],1)


def test_month_boundary_review_schedule_uses_beijing():
    assert next_review('2026-12-31T15:00:00+00:00')=='2027-01-01T22:25:00+08:00'
    with pytest.raises(ValueError):next_review('2026-12-02T10:00:00')


def test_case_tracking_is_isolated_and_does_not_modify_amounts(finance_db_session):
    snapshot=copy.deepcopy(SNAP);errors=result(ERROR);before=copy.deepcopy((snapshot,errors))
    reconcile_cases(finance_db_session,snapshot,errors,batch_id=1,observed_at=NOW)
    finance_db_session.commit()
    assert len(list_cases(finance_db_session))==1
    assert (snapshot,errors)==before


def test_retained_reserve_comes_from_exact_component_without_new_cost():
    values=result(ERROR)
    values['datasets']['components']=[{'id':'component:a','reserve_cents':12345,'cost_cents':20000,'actual_cents':7655}]
    updated=plan_cases({},SNAP,values,batch_id=1,observed_at=NOW)
    amount=updated['cases'][case_key(ERROR)]['retained_amount']
    assert amount['reserve_cents']==12345 and amount['component_id']=='component:a'


def test_historical_case_view_is_immutable_and_cutoff_cannot_regress(finance_db_session):
    source={**SNAP,'as_of':'2026-12-02'}
    reconcile_cases(finance_db_session,source,result(ERROR),batch_id=1,observed_at=NOW)
    reconcile_cases(finance_db_session,{**CORRECTED,'as_of':'2026-12-02'},result(),batch_id=2,observed_at=NOW)
    assert list_cases(finance_db_session,1)[0]['state']=='open'
    assert list_cases(finance_db_session,2)[0]['state']=='resolved'
    with pytest.raises(ValueError,match='earlier_case_cutoff'):
        reconcile_cases(finance_db_session,{**source,'as_of':'2026-11-30'},result(),batch_id=3,observed_at=NOW)


def test_disappearing_error_with_same_facts_or_changed_rule_never_claims_new_evidence():
    old=plan({},[ERROR],1)
    assert plan(old,[],2)['cases'][case_key(ERROR)]['state']=='awaiting_evidence'
    changed=plan(old,[],2,{**CORRECTED,'implementation_hash':'changed-rule'})
    assert changed['cases'][case_key(ERROR)]['state']=='rule_changed'
    unrelated={**SNAP,'normalized':{'components':[{'id':'component:a'},{'id':'another','actual_cents':999}]}}
    assert plan(old,[],2,unrelated)['cases'][case_key(ERROR)]['state']=='awaiting_evidence'


def test_new_note_revision_blocks_case_changes_even_for_incomplete_financial_book(finance_db_session):
    from app.services import unified_finance_store as store
    store.bump_note_revision(finance_db_session);finance_db_session.commit()
    with pytest.raises(ValueError,match='notes_changed_before_case'):
        reconcile_cases(finance_db_session,{**SNAP,'note_revision':0},result(ERROR),batch_id=1,observed_at=NOW)
    finance_db_session.rollback()
    assert not list_cases(finance_db_session)
