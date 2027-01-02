from copy import deepcopy

import pytest
from app.services.unified_finance_cases import plan_cases, projection, review_rows, reconcile_cases, list_cases
from app.services.unified_finance_source import build_snapshot
from app.services.unified_finance_engine import calculate
from tests.test_unified_finance_settlement_evidence import source, flow

NOW = '2027-01-02T13:45:00+08:00'


@pytest.fixture
def payment():
    snapshot = build_snapshot(source=source(alipay_flows=[flow(reconciliation_type='parts')]))
    result = calculate(snapshot)
    ds = result['datasets']
    ds['exceptions'] = [r for r in ds['exceptions'] if r['code'] in
                        ('cash_outflow_coverage_unresolved','expense_allocation_required')]
    assert not result['can_publish'] and len(ds['exceptions']) == 2
    return snapshot, result


def test_same_payment_one_task_erp_feishu_archive_and_both_checks_kept(payment, finance_db_session):
    snap, result = payment
    before = deepcopy(payment)
    state = reconcile_cases(finance_db_session, snap, result, batch_id=1, observed_at=NOW)
    assert state['open_count']==1 and state['open_signal_count']==2 and state['resolved_count']==0
    assert all(c['blocking'] and c['state']=='open' for c in state['cases'].values())
    row, = list_cases(finance_db_session, 1)
    assert row['pending_cents']==15000 and row['source_id']=='alipay:1'
    assert len(row['source_error_ids'])==2 and row['related_case']['code']=='expense_allocation_required'
    assert list_cases(finance_db_session)==[row]
    projected, = projection([row],1)
    assert '150.00' in projected['处理结果'] and '勿重复扣款' in projected['处理结果']
    legacy = deepcopy(state)
    legacy.pop('payment_review_pairs')
    assert len(review_rows(legacy))==2
    assert payment==before
    assert plan_cases(state,snap,result,batch_id=1,observed_at=NOW)==state


@pytest.mark.parametrize('table,key,bad', [
    ('pending_clearings','source_id','alipay_flows:10'), ('pending_clearings','amount_cents',14999), ('pending_clearings','date','2026-03-02'),
    ('pending_clearings','pending_cents',0), ('pending_clearings','cash_event_id','alipay:10'),
    ('pending_clearings','profit_added_cents',1), ('pending_clearings','paid_evidence',False),
    ('pending_clearings','deduplication_confirmed',True),
    ('cash_treatment','issues',['尚缺费用或核销对应','额外问题']),
    ('cash_treatment','excess_cents',1), ('cash_treatment','amount_cents',-14999),
    ('cash_treatment','allocated_cents',1), ('cash_treatment','source_id','alipay_flows:10'),
    ('exceptions','blocking',False), ('exceptions','month','2027-03'),
])
def test_disagreement_or_new_problem_keeps_both_checks(payment,table,key,bad):
    snap, result = payment
    old = plan_cases({},snap,result,batch_id=1,observed_at=NOW)
    result['datasets'][table][0][key] = bad
    new = plan_cases(old,snap,result,batch_id=2,observed_at=NOW)
    assert new['open_count']==len(review_rows(new))==2 and not new['resolved_count']
    assert len(review_rows(old))==1


@pytest.mark.parametrize('table',['cash_treatment','exceptions','pending_clearings'])
def test_duplicate_sources_never_hide_a_second_check(payment,table):
    snap,result = payment
    result['datasets'][table].append(deepcopy(result['datasets'][table][0]))
    state = plan_cases({},snap,result,batch_id=1,observed_at=NOW)
    assert state['open_count']==len(review_rows(state))==2


def test_only_final_balance_can_group_after_partial_allocation(payment):
    snap,result = payment
    d = result['datasets']
    d['cash_treatment'][0].update(allocated_cents=2200,pending_cents=12800)
    next(e for e in d['exceptions'] if 'pending_cents' in e)['pending_cents']=12800
    original = plan_cases({},snap,result,batch_id=1,observed_at=NOW)
    assert len(review_rows(original))==2
    d['pending_clearings'][0].update(pending_cents=12800,amount_cents=12800)
    changed = plan_cases(original,snap,result,batch_id=2,observed_at=NOW)
    one, = review_rows(changed)
    assert one['pending_cents']==12800
    d['exceptions'].pop()
    later=plan_cases(changed,snap,result,batch_id=3,observed_at=NOW)
    assert not later['resolved_count'] and len(review_rows(later))==2
