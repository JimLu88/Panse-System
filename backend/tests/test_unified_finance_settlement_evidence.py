from copy import deepcopy

import pytest

from app.services.unified_finance_source import build_snapshot
from app.services.unified_finance_engine import calculate
from app.services.unified_finance_settlement_evidence import settlement_cash_evidence


def order(**overrides):
    return {'id': 1, 'order_no': 'O1', 'order_date': '2026-06-02', 'status': 'signed',
            'paid_amount': '1000', 'refund_amount': '0', 'qty': 1,
            'wood_cost_est': '200', 'est_parts': '20', 'est_packing': '50',
            'est_logistics': '100', 'est_install': '80', **overrides}


def source(**tables):
    return {'observed_at': '2026-07-31T12:00:00+08:00', 'tables': tables, 'settings': []}


def flow(**overrides):
    return {'id': 1, 'account': '主力号', 'transaction_no': 'TX1', 'transaction_type': '付款',
            'transaction_time': '2026-07-02T10:00:00+08:00', 'amount': '-150',
            'reconciliation_type': 'factory_payment', **overrides}


def component(result, category):
    return next(c for c in result['datasets']['components'] if c['id'] == f'order:O1:{category}')


@pytest.mark.parametrize('category,table,row', [
    ('packing', 'packing_bills', {'id': 1, 'matched_order_no': 'O1', 'packing_fee': '30', 'bill_month': '2026-06'}),
    ('logistics', 'logistics_bills', {'id': 1, 'order_no': 'O1', 'freight_amount': '30', 'row_type': 'detail'}),
    ('install', 'wanshifu_orders', {'id': 1, 'matched_order_no': 'O1', 'net_amount': '30', 'status': '交易成功'}),
])
def test_original_bill_replaces_estimate_in_original_order_month(category, table, row):
    raw = source(orders=[order(**{f'actual_{category}': '30'})], **{table: [row]})
    before = deepcopy(raw)
    actual = component(calculate(build_snapshot(source=raw)), category)
    assert actual['cost_cents'] == 3000 and actual['reserve_cents'] == 0
    assert actual['month'] == '2026-06' and actual['paid_cents'] == 0
    assert raw == before  # A cost invoice is not proof of a payment.


@pytest.mark.parametrize('mutation', [
    {'packing_fee': '29'}, {'matched_order_no': 'OTHER'}, {'excluded': True},
    {'row_date': '2026-08-01'}, {'packing_fee': '0'},
])
def test_nonmatching_bill_does_not_release_original_estimate(mutation):
    bill = {'id': 1, 'matched_order_no': 'O1', 'packing_fee': '30', **mutation}
    raw = source(orders=[order(actual_packing='30')], packing_bills=[bill])
    assert component(calculate(build_snapshot(source=raw)), 'packing')['cost_cents'] == 5000


def test_factory_partial_payment_of_prior_month_is_not_a_july_expense():
    raw = source(orders=[order(actual_cost='200')], alipay_flows=[flow()],
        factory_orders=[{'id': 1, 'platform_order_no': 'O1', 'qty': 1, 'factory_bill_amount': '200',
                         'payment_status': 'paid', 'settlement_payment_id': 9}],
        factory_settlement_payments=[{'id': 9, 'settlement_month': '2026-06', 'paid_amount': '200',
                                     'alipay_flow_no': 'TX1'}])
    snapshot = build_snapshot(source=raw)
    assert not any(c['category'] == '待核归属预留' for c in snapshot['normalized']['components'])
    candidate = next(c for c in snapshot['normalized']['period_expense_candidates'] if c['id'].startswith('settlement-clearing:'))
    assert candidate['amount_cents'] == 15000
    assert candidate['order_allocation_confirmed'] is False
    assert not snapshot['normalized']['allocations']
    result = calculate(snapshot)
    assert next(m for m in result['datasets']['months'] if m['month'] == '2026-07')['period_cost_cents'] == 0
    assert component(result, 'wood')['cost_cents'] == 20000
    assert component(result, 'wood')['outstanding_cents'] == 20000  # no invented paid flag


def test_reversed_factory_record_cannot_clear_payment():
    raw = source(alipay_flows=[flow()], factory_orders=[{'id': 1, 'settlement_payment_id': 9, 'payment_status': 'paid'}],
        factory_settlement_payments=[{'id': 9, 'paid_amount': '200', 'alipay_flow_no': 'TX1', 'reversed_at': '2026-07-03'}])
    assert sum(c['amount_cents'] for c in build_snapshot(source=raw)['normalized']['period_expense_candidates'] if not c.get('deduplication_confirmed')) > 0


def test_multiple_explicit_batch_transfers_clear_once():
    cash = [{'id': f'alipay:{i}', 'source_id': f'alipay_flows:{i}', 'amount_cents': -v, 'kind': 'unclassified'}
            for i, v in [(1, 15000), (2, 5000)]]
    tables = {'alipay_flows': [flow(), flow(id=2, transaction_no='TX2')],
        'factory_orders': [{'id': 1, 'settlement_payment_id': 9, 'payment_status': 'paid'}],
        'factory_settlement_payments': [{'id': 9, 'paid_amount': '200', 'alipay_flow_no': 'TX1;TX2;TX1'}]}
    result = settlement_cash_evidence(tables, cash)
    assert sum(r['amount_cents'] for rows in result.values() for r in rows) == 20000
    tables['factory_settlement_payments'][0]['paid_amount'] = '199'
    assert settlement_cash_evidence(tables, cash) == {}


def test_packing_allocation_overrides_old_factory_payment_classification():
    raw = source(alipay_flows=[flow(amount='-50')],
        packing_bills=[{'id': 1, 'bill_month': '2026-06', 'packing_fee': '50', 'matched_order_no': 'O1'}],
        packing_payment_allocations=[{'id': 1, 'alipay_flow_id': 1, 'bill_month': '2026-06', 'amount': '50'}])
    n = build_snapshot(source=raw)['normalized']
    assert not n['components']
    assert n['period_expense_candidates'][0]['evidence'][0]['category'] == 'packing'


def test_cancelled_order_legacy_amount_is_not_a_completed_sale():
    n = build_snapshot(source=source(orders=[order(status='cancelled')]))['normalized']
    assert not n['orders'] and not n['components']
    assert n['source_coverage'][0]['counts']['inactive_not_a_sale'] == 1


def test_cancelled_order_real_cash_stays_visible_and_unresolved():
    raw = source(orders=[order(status='cancelled')], alipay_flows=[flow(amount='100',
        reconciliation_type='customer_payment', platform_order_no='O1')])
    n = build_snapshot(source=raw)['normalized']
    assert not n['orders'] and n['cash_events'][0]['amount_cents'] == 10000
    assert any(g['code'] == 'inactive_order_net_receipt' for g in n['gaps'])


def test_cancelled_order_incurred_cost_is_not_erased():
    n = build_snapshot(source=source(orders=[order(status='cancelled', actual_cost='50')]))['normalized']
    assert not n['orders'] and n['components'][0]['estimate_cents'] == 5000
    assert any(g['code'] == 'inactive_order_incurred_cost' for g in n['gaps'])


@pytest.mark.parametrize('kind', ['aftersales', 'parts'])
def test_classified_but_unallocated_expense_is_not_silently_dropped(kind):
    n = build_snapshot(source=source(alipay_flows=[flow(amount='-50', reconciliation_type=kind)]))['normalized']
    assert not n['components'] and not n['allocations']
    assert sum(c['amount_cents'] for c in n['period_expense_candidates'] if not c.get('deduplication_confirmed')) == 5000
    assert any(g['code'] == 'expense_allocation_required' for g in n['gaps'])


def test_exact_platform_aftersales_already_in_order_refund_not_deducted_twice():
    oid = '123456789012'
    raw = source(orders=[order(order_no=oid, refund_amount='50')],
        alipay_flows=[flow(amount='-50', account='企业号', reconciliation_type='aftersales',
            remark=f'售后支付-ORIGINAL-T200P{oid}')])
    n = build_snapshot(source=raw)['normalized']
    assert not any(c['category'] == '待核归属预留' for c in n['components'])
    assert any(c['id'].startswith('refund-clearing:') for c in n['period_expense_candidates'])
    raw['tables']['orders'][0]['refund_amount'] = '40'
    n = build_snapshot(source=raw)['normalized']
    assert sum(c['amount_cents'] for c in n['period_expense_candidates'] if not c.get('deduplication_confirmed')) == 5000


def test_partial_confirmed_aftersales_preserves_only_unallocated_remainder():
    raw = source(orders=[order()], alipay_flows=[flow(amount='-50', reconciliation_type='aftersales')],
        after_sales=[{'id': 8, 'platform_order_no': 'O1', 'direct_compensation': '30'}],
        after_sales_payment_links=[{'id': 1, 'order_id': 1, 'alipay_flow_id': 1, 'after_sales_id': 8,
            'allocated_amount': '30', 'status': 'confirmed', 'category': 'misc_after_sales',
            'accounting_target': 'aftersales'}])
    n = build_snapshot(source=raw)['normalized']
    assert sum(c['amount_cents'] for c in n['period_expense_candidates'] if not c.get('deduplication_confirmed')) == 2000
    assert sum(a['amount_cents'] for a in n['allocations']) == 3000
    raw['tables']['alipay_flows'][0]['amount'] = '-30'
    n = build_snapshot(source=raw)['normalized']
    assert not any(c['category'] == '待核归属预留' for c in n['components'])


def test_confirmed_topup_does_not_regenerate_furniture_estimate():
    raw = source(orders=[order(order_no='123456789012'), order(id=2, order_no='223456789012',
        remark='用户确认补差价无独立成本，成本归主订单 123456789012；平台扣点及税费不变')])
    n = build_snapshot(source=raw)['normalized']
    child = [c for c in n['components'] if c['order_id'] == '223456789012']
    assert {c['category'] for c in child} == {'transferred_product_cost', 'platform', 'tax'}
    assert child[0]['estimate_cents'] == 0
    raw['tables']['orders'].pop(0)
    n = build_snapshot(source=raw)['normalized']
    assert any(g['code'] == 'primary_cost_transfer_conflict' for g in n['gaps'])
    assert any(c['category'] == 'wood' for c in n['components'])


@pytest.mark.parametrize('target', ['主单', '新主单', '重拍主单', '重拍主订单'])
def test_full_refund_cost_transferred_to_repurchase_preserves_fee(target):
    raw = source(orders=[order(order_no='123456789012'), order(id=2, order_no='223456789012',
        refund_amount='1000', actual_packing='0', actual_logistics='0', actual_install='0',
        remark=f'用户要求原退单223456789012全部成本账单归入{target}123456789012。原始交易及退款保留。')],
        order_settlements=[{'id': 1, 'order_no': '223456789012', 'pay_no': 'FEE1',
            'settle_time': '2026-07-02T10:00:00+08:00', 'income': '0', 'expense': '6',
            'description': '支付手续费', 'entry_type': '扣费'}])
    result = calculate(build_snapshot(source=raw))
    child = next(o for o in result['datasets']['orders'] if o['id'] == '223456789012')
    assert child['revenue_cents'] == 0 and child['cost_cents'] == 600
    assert any(c['category'] == 'transferred_product_cost' and c['order_id'] == child['id']
               for c in result['datasets']['components'])
    raw['tables']['orders'][1]['actual_logistics'] = '20'
    n = build_snapshot(source=raw)['normalized']
    assert any(g['code'] == 'primary_cost_transfer_conflict' for g in n['gaps'])
    assert not any(c['category'] == 'transferred_product_cost' for c in n['components'])


def test_explicit_socket_cost_does_not_receive_cabinet_estimates():
    raw = source(orders=[order(theoretical_cost='77', actual_parts='69', actual_logistics='8',
        actual_cost='0', actual_packing='0', actual_install='0',
        remark='用户确认本单为Type-C+USB插座：插座成本69元，运费8元，总成本77元；不套用餐边柜木作。')])
    n = build_snapshot(source=raw)['normalized']
    assert sum(c['estimate_cents'] for c in n['components'] if c['category'] not in {'platform', 'tax'}) == 7700
    raw['tables']['orders'][0]['theoretical_cost'] = '78'
    assert any(c['category'] == 'wood' for c in build_snapshot(source=raw)['normalized']['components'])


@pytest.mark.parametrize('instruction', [
    '用户确认：补差价订单223456789012全部履约成本归主订单123456789012；补差价单实际履约成本为0。',
    '用户要求原退单223456789012全部成本账单归入重拍主单123456789012。',
])
def test_receiver_copy_of_transfer_note_keeps_costs_without_false_conflict(instruction):
    raw = source(orders=[order(order_no='123456789012', actual_cost='200'),
                         order(id=2, order_no='223456789012')])
    before = build_snapshot(source=raw)['normalized']
    raw['tables']['orders'][0]['remark'] = instruction
    original = deepcopy(raw)
    after = build_snapshot(source=raw)['normalized']
    assert after['components'] == before['components']
    assert after['cash_events'] == before['cash_events']
    assert not any(g['code'] == 'primary_cost_transfer_conflict' for g in after['gaps'])
    assert raw == original


@pytest.mark.parametrize('donor', ['123456789012', '999456789012'])
def test_self_transfer_or_missing_donor_remains_explicit_conflict(donor):
    raw = source(orders=[order(order_no='123456789012',
        remark=f'用户要求原退单{donor}全部成本账单归入重拍主单123456789012。')])
    n = build_snapshot(source=raw)['normalized']
    assert any(g['code'] == 'primary_cost_transfer_conflict' for g in n['gaps'])
    assert not any(c['category'] == 'transferred_product_cost' for c in n['components'])


def test_sales_tax_payment_only_consumes_existing_same_period_provision():
    raw = source(orders=[order()], alipay_flows=[flow(amount='-15', reconciliation_type='tax', remark='第二季度无票税额'),
        flow(id=2, transaction_no='TX2', amount='-10', reconciliation_type='tax', remark='6月开票税费')])
    n = build_snapshot(source=raw)['normalized']
    # Original tax provision 20 is retained; only the 5 excess can be extra.
    pending = [c for c in n['period_expense_candidates'] if not c.get('deduplication_confirmed')]
    assert sum(c['amount_cents'] for c in pending) == 500
    tax = next(c for c in n['components'] if c['category'] == 'tax')
    assert tax['estimate_cents'] == 2000 and not tax['actuals']


def test_other_tax_cannot_consume_sales_tax_provision():
    raw = source(orders=[order()], alipay_flows=[flow(amount='-15', reconciliation_type='tax', remark='第二季度无票税额滞纳金')])
    n = build_snapshot(source=raw)['normalized']
    assert any(c['amount_cents'] == 1500 and not c.get('deduplication_confirmed') for c in n['period_expense_candidates'])


def test_refund_reduces_estimate_but_does_not_erase_real_platform_fee():
    raw = source(orders=[order(refund_amount='1000', platform_fee='8', platform_field_state={'platform_fee_basis':'confirmed_amount'})])
    r = calculate(build_snapshot(source=raw))
    assert component(r, 'platform')['cost_cents'] == 800
    assert component(r, 'tax')['cost_cents'] == 0
