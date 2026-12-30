from copy import deepcopy
import pytest

from app.services.unified_finance_hash import canonical_digest
from app.services.unified_finance_source import build_snapshot
from app.services.unified_finance_engine import calculate


def example():
    number = '1' * 32
    sha = 'a' * 64
    flow = dict(id=6, transaction_no=number, account='主力号', counterparty='用户（甲乙）',
                transaction_time='2026-10-22T10:00:00+08:00', amount='-5000', transaction_type='即时到账交易',
                reconciliation_status='open', reconciliation_type='salary', remark='7月工资 7月工资')
    staff = dict(id=3, name='甲乙', active_from='2026-04-01', monthly_cost='5000')
    proof = dict(flow_id=6, transaction_no=number, staff_id=3, month='2026-07', memo='7月工资',
                 source='archive', document_sha256=sha, source_line=9, amount_cents=500000,
                 state='交易成功', direction='支出', timestamp='2026-10-22 10:00:00', recorded=flow['transaction_time'])
    return dict(alipay_flows=[flow], staff_salaries=[staff], imported_files=[dict(id=9,file_hash=sha,kind='alipay')]), proof


def run(t, p, **extras):
    receipts = [p] if p else []
    ev = dict(schema='panse.phone-repayment-evidence.v1', salary_receipts=receipts,
              salary_digest=canonical_digest(receipts))
    ev.update(extras)
    s = build_snapshot(source=dict(as_of='2026-12-30', tables=t, settings=[]), cash_direction_evidence=ev)
    before = deepcopy(s)
    result = calculate(s)['datasets']
    assert before == s and s['tables'] == t
    return result


@pytest.mark.parametrize('phone',[True,False])
def test_attaches_to_original_month_only(phone):
    t,p = example()
    extra = {}
    if phone:
        t['imported_files'] = []
        p.update(source='phone',memo='转账到银行卡-7月工资')
        t['alipay_flows'][0].update(remark=p['memo'],counterparty='甲乙')
        extra = dict(documents={p['document_sha256']:dict(verified_original=True)})
    old, new = run(t,None), run(t,p,**extra)
    assert all(old[k] == new[k] for k in ('cash_events','accounts'))
    assert new['cashflow'][0]['available_cents'] == old['cashflow'][0]['available_cents']
    assert new['cashflow'][0]['outstanding_cents'] == 4000000
    assert [dict(r,anomaly_count=0) for r in new['months']] == [dict(r,anomaly_count=0) for r in old['months']]
    assert [(r['id'],r['paid_cents']) for r in new['components'] if r['paid_cents']] == [
        ('fixed:salary:3:2026-07',500000)]
    assert old['cash_treatment'][0]['pending_cents'] == 500000
    assert new['cash_treatment'][0]['pending_cents'] == 0
    assert not new['cash_treatment'][0]['needs_review']


@pytest.mark.parametrize('case', ['absent','prior_year','future','unverified','wrong_staff','time','amount',
    'note','ambiguous','duplicate','refund','manual','transfer','referenced','linked','reclassified','terminated',
    'other_order','changed_archive','phone_no_doc','changed_amount','other_party','another_month','new_memo'])
def test_fail_closed(case):
    t,p = example()
    f = t['alipay_flows'][0]
    if case=='absent': t['imported_files']=[]
    if case=='prior_year': p.update(month='2025-07')
    if case=='future': p.update(month='2026-12',memo='12月工资'); f.update(remark='12月工资')
    if case=='unverified': p.update(state='处理中')
    if case=='wrong_staff': p.update(staff_id=4)
    if case=='time': p.update(timestamp='2026-10-22 10:00:01')
    if case=='amount': p.update(amount_cents=500001)
    if case=='note': f.update(remark='7月工资 代付')
    if case=='ambiguous': t['staff_salaries'].append(dict(t['staff_salaries'][0],id=4))
    if case=='duplicate': t['alipay_flows'].append(dict(f,id=8,transaction_no='2'*32,reconciliation_type=None))
    if case=='refund': t['alipay_flows'].append(dict(f,id=8,transaction_no=f['transaction_no']+'_123',amount='5000',remark='退款'))
    if case=='manual': f.update(reconciliation_status='locked')
    if case=='transfer': f.update(reconciliation_type='internal_transfer')
    if case=='referenced': t['factory_settlement_payments']=[dict(id=7,alipay_flow_no='abc,'+f['transaction_no'])]
    if case=='linked': t['supplier_bill_payments']=[dict(id=7,flow_id=6)]
    if case=='reclassified': f.update(reconciliation_type='other')
    if case=='terminated': t['staff_salaries'][0].update(active_to='2026-06-30')
    if case=='other_order': f.update(platform_order_no='abc')
    if case=='changed_archive': t['imported_files'][0].update(file_hash='b'*64)
    if case=='phone_no_doc': p.update(source='phone')
    if case=='changed_amount': t['staff_salaries'][0].update(monthly_cost='4000')
    if case=='other_party': f.update(counterparty='用户甲乙')
    if case=='another_month': p.update(month='2026-08')
    if case=='new_memo': p.update(memo='中秋工资'); f.update(remark=p['memo'])
    assert run(t,p) == run(t,None)


def test_duplicate_or_changed_proof_rejected():
    t,p = example()
    with pytest.raises(ValueError,match='salary_receipt_digest'):
        run(t,p,salary_digest='0'*64)
    with pytest.raises(ValueError,match='salary_receipt_duplicate'):
        run(t,p,salary_receipts=[p,p],salary_digest=canonical_digest([p,p]))

def test_supplier_payment_reference_frozen_and_triggered():
    from app.services.unified_finance_triggers import SOURCE_TABLES
    assert 'supplier_bill_payments' in SOURCE_TABLES
    t,p = example()
    t['supplier_bill_payments'] = [dict(id='a', flow_id=6, bill_id='b', amount='50', snapshot={'private':1},basis='private')]
    def freeze():
        return build_snapshot(source=dict(as_of='2026-12-30',tables=t,settings=[]))
    a = freeze()
    assert a['tables']['supplier_bill_payments'] == [dict(id='a',flow_id=6,bill_id='b',amount='50')]
    t['supplier_bill_payments'][0]['flow_id'] = 9
    assert a['financial_source_version'] != freeze()['financial_source_version']
