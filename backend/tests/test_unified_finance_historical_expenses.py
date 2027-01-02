from copy import deepcopy

import pytest

from app.services.unified_finance_source import build_snapshot
from app.services.unified_finance_engine import calculate


def source():
    return {'as_of': '2026-12-05', 'tables': {
        'orders': [{'id': 1, 'order_no': '1234567890123456', 'is_refill': True,
                    'status': 'signed', 'order_date': '2026-07-01', 'paid_amount': '100',
                    'refund_amount': None, 'tax': '2'}],
        'refill_records': [{'id': 1, 'order_no': '1234567890123456',
            'refill_date': '2026-07-01', 'commission': '15', 'refill_freight': '5',
            'platform_fee': '0.60', 'total_cost': '20', 'alipay_flow_no': 'PAY1'}],
        'alipay_flows': [{'id': 1, 'account': '主力号', 'transaction_no': 'PAY1',
            'transaction_type': '转账', 'transaction_time': '2026-08-03T10:00:00',
            'amount': '-15', 'balance': '100', 'reconciliation_type': 'refill_transfer'}],
    }, 'settings': []}


def historical(snapshot):
    return [c for c in snapshot['normalized']['components'] if c['id'].startswith('historical-expense:')]


def group_source(linked=False):
    from app.services.unified_finance_hash import canonical_digest
    from app.services.unified_finance_historical_expenses import historical_cash_key
    raw = source()
    t = raw['tables']
    detail, = t['refill_records']
    order, = t['orders']
    order.update(platform='淘宝', refund_amount='0')
    detail.update(order_amount='100', alipay_flow_no='PAY1' if linked else None)
    fee, = t['alipay_flows']
    fee.update(counterparty='原付款方', reconciliation_status='open')
    debit = dict(fee, id=2, amount='-100', transaction_no='PAY2', reconciliation_type='refill_compensation')
    t['alipay_flows'].append(debit)
    t['order_settlements']=[dict(id=7,order_no=order['order_no'], source='wechat',
        entry_type='交易收款',pay_no='W7',income='100',expense='0',settle_time='2026-08-10')]
    def wallet(row, paid):
        return dict(flow_id=row['id'], source_line=row['id'], paid_day='2026-08-03',
            key=historical_cash_key(row), state='交易成功', direction='支出', paid_cents=paid)
    pairs = [dict(document_sha256='a'*64, day='2026-07-01',
        principal=wallet(debit,10000), fee=wallet(fee,1500), lines=[
        dict(order_no=order['order_no'], order_id=1, record_id=1,
             gross_cents=10000, fee_cents=1500, receipt_id=7, pay_no='W7')])]
    return raw,dict(schema='panse.phone-repayment-evidence.v1', documents={'a'*64:{'verified_original':True}},
                    historical_groups=pairs, historical_digest=canonical_digest(pairs))


@pytest.mark.parametrize('linked', [True,False])
def test_historical_pair_separate_zero_controls_and_no_additional_cost(linked):
    from app.services.unified_finance_calculation_center import build_rows, expected_values
    from tests.test_unified_finance_formula_extensions import calculation
    raw, ev = group_source(linked)
    original = deepcopy(raw)
    before = calculate(build_snapshot(source=raw))
    snap = build_snapshot(source=raw, cash_direction_evidence=ev)
    result = calculate(snap)
    assert raw == original
    assert not result['datasets']['orders']
    assert {c['id']:c['cost_cents'] for c in before['datasets']['components']} == {
        c['id']:c['cost_cents'] for c in result['datasets']['components']}
    cash = {r['id']:r for r in result['datasets']['cash_treatment']}
    assert cash['alipay:1']['allocated_cents']==1500
    assert cash['alipay:2']['noncost_cents']==10000 and not cash['alipay:2']['allocated_cents']
    assert all(not r['needs_review'] for r in cash.values())
    calc = calculation()
    rows = build_rows(calc,result,snap)
    assert {r['原流水关联'] for r in rows['foundation_25']} == {'alipay:1','alipay:2'}
    assert {r['原流水关联']:r.get('账单核销分') for r in rows['foundation_12']} == {'alipay:1':None,'alipay:2':10000}
    assert all(v['复核余款分']==0 for v in expected_values(calc,result)['foundation_25'].values())


@pytest.mark.parametrize('case', ['fee_cent','gross_cent','stale_id','refund','dup_order','dup_receipt',
    'dup_tx','missing','later','partial','closed','other_store','claimed','wrong_party','fee_elsewhere',
    'principal_as_fee','no_doc','different_date','cross_account','wrong_payment','competing_return'])
def test_historical_pair_no_guessing_missing_or_competing_evidence(case):
    raw, ev = group_source()
    t = raw['tables']
    fee, principal = t['alipay_flows']
    order, = t['orders']
    detail, = t['refill_records']
    sale, = t['order_settlements']
    if case=='fee_cent': fee['amount']='-15.01'
    if case=='gross_cent': principal['amount']='-99.99'
    if case=='stale_id': sale['pay_no']='other'
    if case=='refund': order['refund_amount']='0.01'
    if case=='dup_order': t['orders'].append(dict(order,id=33))
    if case=='dup_receipt': t['order_settlements'].append(dict(sale,id=77))
    if case=='dup_tx': t['alipay_flows'].append(dict(principal,id=33))
    if case=='competing_return': t['alipay_flows'].append(dict(principal,id=33,transaction_no='PAY2_1',amount='100'))
    if case=='missing': t['order_settlements']=[]
    if case=='later': sale['settle_time']='2027-01-03'
    if case=='partial': sale['income']='99.99'
    if case=='closed': order['status']='cancelled'
    if case=='other_store': order['platform']='小红书'
    if case=='claimed': t['supplier_bill_payments']=[dict(id=51,flow_id=2)]
    if case=='wrong_party': principal['counterparty']='other'
    if case=='fee_elsewhere': detail['alipay_flow_no']='PAY0'
    if case=='principal_as_fee': detail['alipay_flow_no']='PAY2'
    if case=='no_doc': ev['documents']={}
    if case=='different_date': principal['transaction_time']='2026-08-04'
    if case=='cross_account': principal['account']='企业号'
    if case=='wrong_payment': fee['transaction_no']='X'
    snap=build_snapshot(source=raw, cash_direction_evidence=ev)
    assert not any(r.get('principal_receipts') for r in snap['normalized']['cash_events'])
    assert not any(r.get('principal_payment_id') for r in snap['normalized']['cash_events'])


def test_historical_pair_rejects_edited_or_reused_receipts():
    from app.services.unified_finance_hash import canonical_digest
    raw,ev=group_source()
    ev['historical_groups'] *= 2
    with pytest.raises(ValueError,match='historical_group_digest'):
        build_snapshot(source=raw,cash_direction_evidence=ev)
    ev['historical_digest']=canonical_digest(ev['historical_groups'])
    with pytest.raises(ValueError,match='historical_group_reused'):
        build_snapshot(source=raw,cash_direction_evidence=ev)


def test_saved_details_once_principal_excluded_payment_clears_original_month():
    raw = source(); original = deepcopy(raw)
    snap = build_snapshot(source=raw); result = calculate(snap)
    assert raw == original and snap['tables'] == original['tables']
    assert snap['normalized']['orders'] == []
    components = historical(snap)
    assert len(components) == 4
    assert sum(c['estimate_cents'] for c in components) == 2460
    assert all(c['month'] == '2026-07' for c in components)
    assert sum(a['amount_cents'] for a in snap['normalized']['allocations']) == 1500
    assert snap['normalized']['cash_events'][0]['amount_cents'] == -1500
    assert snap['normalized']['cash_events'][0]['source_category'] == 'historical_commission'
    assert not [e for e in result['datasets']['exceptions'] if e['code'] in {'invalid_component', 'invalid_payment', 'invalid_allocation'}]
    assert snap == build_snapshot(source=snap)


def test_two_records_share_one_exact_payment_without_copying_whole_amount():
    raw = source()
    raw['tables']['orders'].append(dict(raw['tables']['orders'][0], id=2, order_no='2234567890123456'))
    raw['tables']['refill_records'].append(dict(raw['tables']['refill_records'][0], id=2, order_no='2234567890123456'))
    raw['tables']['alipay_flows'][0]['amount'] = '-30'
    snap = build_snapshot(source=raw)
    assert len(snap['normalized']['payments']) == 1
    assert [a['amount_cents'] for a in snap['normalized']['allocations']] == [1500, 1500]
    assert sum(a['amount_cents'] for c in historical(snap) for a in c['actuals']) == 3000


@pytest.mark.parametrize('change', [{'is_refill': False}, {'refund_amount': '10'}])
def test_invalid_order_evidence_never_posted_as_historical_expense(change):
    raw = source(); raw['tables']['orders'][0].update(change)
    snap = build_snapshot(source=raw)
    assert not historical(snap)
    assert any(g['code'] == 'historical_expense_identity_review' for g in snap['normalized']['gaps'])


@pytest.mark.parametrize('table', ['orders', 'refill_records'])
def test_duplicate_identity_is_not_silently_counted(table):
    raw = source(); raw['tables'][table].append(dict(raw['tables'][table][0], id=2))
    assert not historical(build_snapshot(source=raw))


@pytest.mark.parametrize('field', ['commission'])
def test_missing_detail_never_filled_from_total_or_principal(field):
    raw = source(); raw['tables']['refill_records'][0][field] = None
    snap = build_snapshot(source=raw)
    component = next(c for c in historical(snap) if c['id'].endswith(':'+field))
    assert component['estimate_cents'] is None and component['conservative_cents'] is None
    assert any(g['code'] == 'historical_expense_amount_missing' and g['blocking'] for g in snap['normalized']['gaps'])


def test_incomplete_group_cannot_clear_partial_known_rows():
    raw = source()
    raw['tables']['refill_records'].append(dict(raw['tables']['refill_records'][0], id=2, order_no='missing', commission='0'))
    snap = build_snapshot(source=raw)
    assert not snap['normalized']['payments']
    assert not any(c['actuals'] for c in historical(snap))


def test_actual_two_account_transfer_never_reclassified_as_fee():
    raw = source()
    raw['tables']['alipay_flows'].append(dict(raw['tables']['alipay_flows'][0], id=2, account='企业号', amount='15'))
    snap = build_snapshot(source=raw)
    assert not any(c['category'] == '历史佣金' for c in historical(snap))
    assert all(e['kind'] == 'internal_transfer' for e in snap['normalized']['cash_events'])


def test_generic_payment_reserve_replaced_not_doubled():
    raw = source(); raw['tables']['alipay_flows'][0]['reconciliation_type'] = 'pending_review'
    snap = build_snapshot(source=raw)
    assert not any(c['id'] == 'cash-expense:1' for c in snap['normalized']['components'])
    assert len(snap['normalized']['allocations']) == 1
    assert sum(c['estimate_cents'] for c in historical(snap)) == 2460


def test_other_expense_classification_is_not_rewritten():
    raw = source(); raw['tables']['alipay_flows'][0]['reconciliation_type'] = 'ai_software'
    snap = build_snapshot(source=raw)
    assert snap['normalized']['cash_events'][0]['source_category'] == 'ai_software'
    assert not any(c['category'] == '历史佣金' for c in historical(snap))


def test_known_zero_remains_zero_no_total_added():
    raw = source(); raw['tables']['refill_records'][0].update(commission='0', total_cost='999')
    snap = build_snapshot(source=raw)
    assert sum(c['estimate_cents'] for c in historical(snap)) == 960


def test_shipped_historical_order_keeps_saved_estimates_before_signoff():
    raw=source();raw['tables']['orders'][0]['status']='shipped'
    raw['tables']['alipay_flows']=[]
    snap=build_snapshot(source=raw)
    assert len(historical(snap))==4
    assert not any(c['actuals'] for c in historical(snap))
    assert not snap['normalized']['orders']


def test_cancelled_order_only_retains_exactly_paid_commission_not_goods_or_tax():
    raw=source();raw['tables']['orders'][0]['status']='cancelled'
    snap=build_snapshot(source=raw);costs=historical(snap)
    assert len(costs)==1 and costs[0]['category']=='历史佣金'
    assert costs[0]['actuals'][0]['amount_cents']==1500
    assert not snap['normalized']['orders']
    raw['tables']['alipay_flows']=[]
    snap=build_snapshot(source=raw)
    assert not historical(snap)
    assert any(g['code']=='historical_expense_identity_review' for g in snap['normalized']['gaps'])


def test_complete_original_period_record_does_not_require_sales_order():
    raw=source();raw['tables']['orders']=[]
    raw['tables']['refill_records'][0].update(order_no='P000000000000000001\nP000000000000000002',order_amount='100')
    saved=deepcopy(raw);snap=build_snapshot(source=raw);result=calculate(snap)
    assert raw==saved and not snap['normalized']['orders']
    costs=historical(snap)
    assert len(costs)==4 and sum(c['estimate_cents'] for c in costs)==2260
    assert all(c['source_basis']['sales_order_linked'] is False for c in costs)
    assert sum(a['amount_cents'] for a in snap['normalized']['allocations'])==1500
    assert not any(g['code']=='historical_expense_identity_review' for g in snap['normalized']['gaps'])
    assert next(c for c in costs if c['category']=='platform')['estimate_cents']==60
    assert next(c for c in costs if c['category']=='tax')['estimate_cents']==200


@pytest.mark.parametrize('field',['alipay_flow_no','order_amount','refill_freight','commission','platform_fee'])
def test_incomplete_standalone_record_does_not_invent_an_order_or_cost(field):
    raw=source();raw['tables']['orders']=[];raw['tables']['refill_records'][0].update(order_amount='100')
    raw['tables']['refill_records'][0][field]=None
    assert not historical(build_snapshot(source=raw))


def test_original_platform_debit_covers_saved_fee_without_summing_both():
    raw = source()
    raw['tables']['alipay_flows'].append({'id': 2, 'account': '企业号', 'transaction_no': 'FEE',
        'transaction_type': '交易分账', 'transaction_time': '2026-09-01T10:00:00', 'amount': '-0.70',
        'balance': '99', 'reconciliation_type': 'platform_fee', 'platform_order_no': '1234567890123456',
        'remark': '基础软件服务费(1234567890123456)扣款'})
    snap = build_snapshot(source=raw); result = calculate(snap)
    component = next(c for c in result['datasets']['components'] if c['id'].endswith(':platform'))
    assert component['cost_cents'] == 260 and component['paid_cents'] == 70
    assert component['month'] == '2026-07'
    assert next(c for c in result['datasets']['cash_treatment'] if c['id']=='alipay:2')['excess_cents'] == 0


def test_conflicting_order_text_does_not_clear_platform_fee():
    raw = source()
    raw['tables']['alipay_flows'].append({'id': 2, 'account': '企业号', 'transaction_no': 'FEE',
        'transaction_type': '交易分账', 'transaction_time': '2026-09-01T10:00:00', 'amount': '-0.70',
        'balance': '99', 'reconciliation_type': 'platform_fee', 'platform_order_no': '1234567890123456',
        'remark': '基础软件服务费(2234567890123456)扣款'})
    snap = build_snapshot(source=raw)
    assert not next(c for c in historical(snap) if c['id'].endswith(':platform'))['actuals']


@pytest.mark.parametrize('configured,expected', [(None,500), ('8',800), ('0',0)])
def test_missing_freight_uses_existing_import_default_in_visible_formula(configured, expected):
    raw = source(); raw['tables']['refill_records'][0]['refill_freight'] = None
    if configured is not None:
        raw['settings'].append({'key': 'refill_freight_default', 'value_plain': configured})
    snap = build_snapshot(source=raw)
    component = next(c for c in historical(snap) if c['id'].endswith(':refill_freight'))
    assert component['estimate_cents'] == expected and not component['actuals']
    assert component['source_basis']['original_default_freight_used'] is True
    formula = next(f for f in snap['normalized']['price_formula_rows'] if f['id']==component['source_basis']['estimate_formula_id'])
    assert formula['unit_amount_cents']==expected and formula['quantity_numerator']==1


def test_saved_freight_zero_preserved_and_invalid_freight_not_defaulted():
    raw=source(); row=raw['tables']['refill_records'][0]
    row['refill_freight']='0'
    assert next(c for c in historical(build_snapshot(source=raw)) if c['id'].endswith(':refill_freight'))['estimate_cents']==0
    row['refill_freight']='-1'
    assert next(c for c in historical(build_snapshot(source=raw)) if c['id'].endswith(':refill_freight'))['estimate_cents'] is None


def test_historical_fees_share_original_rate_rule_and_visible_formulas():
    from app.services.unified_finance_price_formulas import build_price_rows, expected_price_values
    from tests.test_unified_finance_price_formulas import Calc
    raw=source(); raw['settings']=[{'key':'fin_platform_activity_rate','value_plain':'0.10'}]
    snap=build_snapshot(source=raw); result=calculate(snap); calc=Calc()
    build_price_rows(calc,result,snap)
    values=expected_price_values(calc,result)['calculation_07']
    assert values['B:historical-expense:1:platform:formula']['核算分']==1060
    assert values['B:historical-expense:1:tax:formula']['核算分']==200
    assert not snap['normalized']['orders']

def settled_fee_pair():
    from app.services.unified_finance_platform_extras import statement_key
    raw = source()
    t = raw['tables']
    order, = t['orders']
    order.update(platform='淘宝', refund_amount='0')
    t['refill_records'][0]['order_amount'] = '100'
    no = order['order_no']
    common = dict(account='企业号', transaction_time='2026-09-01T10:00:00',
                  transaction_no='PAIR', related_order_no='T200P'+no)
    credit = dict(common, id=2, transaction_type='交易付款', amount='100', balance='302',
                  reconciliation_type='customer_payment')
    fee = dict(common, id=3, transaction_type='交易分账', amount='-0.60', balance='301.40',
               reconciliation_type='platform_fee', remark=f'原件 基础软件服务费({no})扣款')
    t['alipay_flows'].extend([credit, fee])
    t['order_settlements'] = [
        dict(id=f['id'], order_no=no, source='alipay', settle_time=f['transaction_time'],
             entry_type=f['transaction_type'], pay_no=statement_key(f), remark=f.get('remark'),
             expense=expense, income=income)
        for f, expense, income in ((credit,'0','100'), (fee,'0.60','0'))]
    return raw


def test_historical_exact_fee_mirror_clears_only_paid_portion():
    raw = settled_fee_pair()
    before = deepcopy(raw)
    snap = build_snapshot(source=raw)
    ds = calculate(snap)['datasets']
    assert raw == before
    fee, = [c for c in ds['components'] if c['category']=='platform']
    assert fee['cost_cents']==260 and fee['paid_cents']==60 and fee['outstanding_cents']==200
    assert not fee['all_confirmed']
    assert fee['month']=='2026-07'
    debit, = [r for r in ds['cash_treatment'] if r['id']=='alipay:3']
    assert not debit['needs_review'] and debit['allocated_cents']==60 and debit['pending_cents']==0
    component, = [c for c in historical(snap) if c['id']==fee['id']]
    assert component['actuals'][0]['evidence']['settlement_source_id']=='order_settlements:3'


@pytest.mark.parametrize('case', ['same_debit','suffix','second_charge','duplicate_bill','sale_id',
    'credit_amount','cent','other_order','competing_id','wrong_time','reversed','refund','no_sale',
    'no_bill','unrelated','wrong_label','missing_date','other_shop','other_ledger','cash_account','claimed_tx'])
def test_historical_fee_requires_both_unique_mirrors(case):
    raw = settled_fee_pair()
    t = raw['tables']
    _, credit, debit = t['alipay_flows']
    sale, bill = t['order_settlements']
    if case=='same_debit': t['alipay_flows'].append(dict(debit,id=4))
    if case=='suffix': t['alipay_flows'].append(dict(debit,id=4,transaction_no='PAIR_1'))
    if case=='second_charge': t['alipay_flows'].append(dict(debit,id=4,transaction_no='OTHER'))
    if case=='duplicate_bill': t['order_settlements'].append(dict(bill,id=11))
    if case=='sale_id': sale['pay_no']='OTHER'
    if case=='credit_amount': credit['amount']='99.99'
    if case=='cent': bill['expense']='0.59'
    if case=='other_order': bill['order_no']='1000000000000000'
    if case=='competing_id': debit['platform_order_no']='1000000000000000'
    if case=='wrong_time': bill['settle_time']='2026-09-01T10:00:01'
    if case=='reversed': bill['remark']=debit['remark']='返还'+debit['remark']
    if case=='refund': t['orders'][0]['refund_amount']='0.01'
    if case=='no_sale': t['alipay_flows'].remove(credit)
    if case=='no_bill': t['order_settlements'].remove(bill)
    if case=='unrelated': debit['related_order_no']='T200P1000000000000000'
    if case=='wrong_label': bill['remark']='其他支出'
    if case=='missing_date': sale['settle_time']=None
    if case=='other_shop': t['orders'][0]['platform']='小红书'
    if case=='other_ledger': sale['source']='wechat'
    if case=='cash_account': debit['account']='主力号'
    if case=='claimed_tx': t['part_purchases']=[dict(id=1,alipay_flow_no='PAIR')]
    snap=build_snapshot(source=raw)
    assert not any(a.get('payment_id')=='payment:alipay:3' for a in snap['normalized']['allocations'])


def test_same_order_gross_receipt_is_not_a_competing_fee_claim():
    raw = settled_fee_pair()
    original = calculate(build_snapshot(source=raw))['datasets']
    raw['tables']['orders'][0]['alipay_flow_no'] = 'PAIR'
    snap = build_snapshot(source=raw)
    ds = calculate(snap)['datasets']
    assert ds['components'] == original['components']
    assert ds['payments'] == original['payments']
    assert ds['orders'] == original['orders']
    fee, = [c for c in ds['components'] if c['category']=='platform']
    assert (fee['paid_cents'],fee['outstanding_cents'],fee['cost_cents']) == (60,200,260)
    row, = [e for e in ds['cash_treatment'] if e['id']=='alipay:3']
    assert not row['needs_review'] and row['allocated_cents']==60 and not row['excess_cents']


@pytest.mark.parametrize('case',['other','both','split','mixed','suffix','supplier','cost','income','reused','return'])
def test_matching_owner_never_overrides_other_claims(case):
    raw = settled_fee_pair()
    t = raw['tables']
    order, = t['orders']
    order['alipay_flow_no'] = 'PAIR'
    if case in ('other','both','split'):
        other = dict(order,id=99,order_no='1234567890123457',alipay_flow_no='X;PAIR' if case=='split' else 'PAIR')
        t['orders'].append(other)
        if case=='other': order['alipay_flow_no']=None
    if case=='mixed': order['alipay_flow_no']='X;PAIR'
    if case=='suffix': order['alipay_flow_no']='PAIR_1'
    if case=='supplier': t['supplier_bill_payments']=[dict(id=2,flow_id=3)]
    if case=='cost': t['daily_operations']=[dict(id=2,alipay_flow_no='X，PAIR')]
    if case=='income': t['supplier_bill_payments']=[dict(id=1,flow_id=2)]
    if case=='reused': t['part_purchases']=[dict(id=3,alipay_flow_no='PAIR_2')]
    if case=='return': t['orders'][0]['refund_amount']='1.00'
    snap=build_snapshot(source=raw)
    assert not any(a.get('payment_id')=='payment:alipay:3' for a in snap['normalized']['allocations'])
