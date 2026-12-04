from copy import deepcopy

import pytest

from app.services.unified_finance_source import build_snapshot
from app.services.unified_finance_engine import calculate
from tests.test_unified_finance_settlement_evidence import source,flow


def rows():
    original=flow(transaction_no='2026072304200133001076970810',amount='-100',
        transaction_type='即时到账交易',reconciliation_type='pending_review',
        counterparty='同一收款方',related_order_no='M1',remark='亲情卡')
    refund={**original,'id':2,'transaction_no':original['transaction_no']+'_2026080100001',
        'amount':'100','reconciliation_type':'refund_in','remark':'退款-亲情卡',
        'transaction_time':'2026-08-01T10:00:00+08:00'}
    return [original,refund]


def run(values=None,cutoff='2026-08-31'):
    raw=source(alipay_flows=values if values is not None else rows())
    before=deepcopy(raw)
    snapshot=build_snapshot(source=raw,as_of=cutoff)
    result=calculate(snapshot)
    assert raw==before
    c=next(c for c in result['datasets']['components'] if c['id']=='cash-expense:1')
    return snapshot,result,c


def test_full_refund_replaces_original_reserve_across_months_without_cash_changes():
    snapshot,result,c=run()
    assert c['month']=='2026-07' and c['estimate_cents']==10000
    assert c['cost_cents']==c['paid_cents']==c['outstanding_cents']==0
    assert c['actual_cents']==0 and c['all_confirmed']
    assert result['datasets']['payments'][0]['refunded_cents']==10000
    assert result['datasets']['payments'][0]['unallocated_cents']==0
    assert [r['amount_cents'] for r in result['datasets']['cash_events']]==[-10000,10000]
    treatment=next(r for r in result['datasets']['cash_treatment'] if r['id']=='alipay:1')
    assert treatment['cleared_cents']==10000 and treatment['reserved_cents']==0
    assert treatment['excess_cents']==0
    refund_treatment=next(r for r in result['datasets']['cash_treatment'] if r['id']=='alipay:2')
    assert '不另记营业收入' in refund_treatment['treatment']
    assert all(m['revenue_cents']==0 for m in result['datasets']['months'])
    assert not any(e['code'] in ('invalid_payment','payment_overallocated','expense_category_unverified') for e in result['datasets']['exceptions'])
    assert any(p['id']=='full_purchase_refund' for p in result['datasets']['calculation_policies'])
    span=next(s for s in result['formula_rows'] if s['component_id']=='cash-expense:1')
    assert span['estimate_cents']==10000 and span['actual_cents']==0 and span['final']


@pytest.mark.parametrize('mutation',[
    {'amount':'99'}, {'amount':'101'}, {'amount':'-100'},
    {'reconciliation_type':'customer_payment'}, {'remark':'转账'},
    {'related_order_no':'M2'}, {'counterparty':'另一个人'}, {'account':'企业号'},
    {'transaction_no':'2026072304200133001076970811_2026080100001'},
    {'transaction_time':'2026-07-01T10:00:00+08:00'},
    {'transaction_time':None},
])
def test_incomplete_or_conflicting_refund_keeps_full_reserve(mutation):
    values=rows();values[1].update(mutation)
    _,_,c=run(values)
    assert c['cost_cents']==10000 and not c['all_confirmed']


def test_future_refund_and_removed_evidence_restore_original_cost():
    assert run(cutoff='2026-07-31')[2]['cost_cents']==10000
    assert run()[2]['cost_cents']==0
    assert run(rows()[:1])[2]['cost_cents']==10000


def test_duplicate_raw_refund_is_not_silently_counted_or_deduped_as_proof():
    values=rows();values.append({**values[1],'id':3})
    assert run(values)[2]['cost_cents']==10000


def test_two_partial_refunds_require_exact_total_and_distinct_identities():
    values=rows();values[1]['amount']='40'
    values.append({**values[1],'id':3,'transaction_no':values[0]['transaction_no']+'_2026080200002',
        'amount':'60','transaction_time':'2026-08-02T10:00:00+08:00'})
    assert run(values)[2]['cost_cents']==0
    values[2]['amount']='61'
    assert run(values)[2]['cost_cents']==10000


def test_existing_explicit_business_cost_category_is_outside_pending_refund_rule():
    values=rows();values[0]['reconciliation_type']='ai_software'
    assert run(values)[2]['cost_cents']==10000


def test_real_case_lifecycle_closes_after_verified_refund_and_reopens_on_reversal():
    from app.services.unified_finance_cases import plan_cases
    old,old_result,_=run(rows()[:1],cutoff='2026-07-31')
    new,new_result,_=run()
    old['implementation_hash']='old-rule';new['implementation_hash']='new-rule'
    before=plan_cases({},old,old_result,batch_id=1,observed_at='2026-08-31T12:00:00+08:00')
    case=next(c for c in before['cases'].values() if c['code']=='expense_category_unverified')
    assert case['retained_amount']['cost_cents']==10000
    after=plan_cases(before,new,new_result,batch_id=2,observed_at='2026-08-31T12:10:00+08:00')
    assert after['cases'][case['id']]['state']=='resolved'
    assert after['cases'][case['id']]['retained_amount']['cost_cents']==0
    assert '无需再补' in after['cases'][case['id']]['resolution']
    reversed_snapshot,reversed_result,_=run(rows()[:1])
    again=plan_cases(after,reversed_snapshot,reversed_result,batch_id=3,observed_at='2026-08-31T12:20:00+08:00')
    assert again['cases'][case['id']]['state']=='reopened'


@pytest.mark.parametrize('mutation',['missing_raw','missing_refund_raw','no_payment','partial_payment','zero_without_proof','other_exception'])
def test_case_cannot_close_from_zero_or_missing_error_alone(mutation):
    from app.services.unified_finance_cases import plan_cases
    old,old_result,_=run(rows()[:1]);new,new_result,_=run()
    old['implementation_hash']='old-rule';new['implementation_hash']='new-rule'
    before=plan_cases({},old,old_result,batch_id=1,observed_at='2026-08-31T12:00:00+08:00')
    case=next(c for c in before['cases'].values() if c['code']=='expense_category_unverified')
    if mutation=='missing_raw':new['tables']['alipay_flows']=[]
    elif mutation=='missing_refund_raw':new['tables']['alipay_flows']=new['tables']['alipay_flows'][:1]
    elif mutation=='no_payment':new_result['datasets']['payments']=[]
    elif mutation=='partial_payment':new_result['datasets']['payments'][0]['refunded_cents']=9900
    elif mutation=='zero_without_proof':new['normalized']['components'][0]['source_basis'].pop('full_refund')
    else:new_result['datasets']['exceptions'].append({'id':'conflict','code':'invalid_component',
        'source_id':'cash-expense:1','message':'conflicting evidence'})
    after=plan_cases(before,new,new_result,batch_id=2,observed_at='2026-08-31T12:10:00+08:00')
    assert after['cases'][case['id']]['state']!='resolved'
