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
