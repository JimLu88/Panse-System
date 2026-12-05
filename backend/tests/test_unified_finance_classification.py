from copy import deepcopy
from hashlib import md5

import pytest

from app.services.unified_finance_classification import RULES, outflow_audit, settlement_cash_links
from app.services.unified_finance_source import build_snapshot
from app.services.unified_finance_engine import calculate
from app.services.unified_finance_directory import foundation_rows
from app.services.unified_finance_catalog import get_catalog
from tests.test_unified_finance_settlement_evidence import source, flow, order


def test_unknown_new_category_cannot_silently_disappear_or_publish():
    raw = source(alipay_flows=[flow(reconciliation_type='future_new_type')])
    saved = deepcopy(raw)
    snapshot = build_snapshot(source=raw)
    result = calculate(snapshot)
    row = result['datasets']['cash_treatment'][0]
    assert row['pending_cents'] == 15000
    assert row['amount_cents'] == -15000 and row['outflow_cents'] == 15000
    assert row['needs_review'] and '分类规则未登记' in row['issues']
    assert not result['can_publish']
    assert any(c['code'] == 'cash_outflow_coverage_unresolved' for c in result['datasets']['exceptions'])
    assert any(r['code'] == 'future_new_type' for r in result['datasets']['classification_rules'])
    assert raw == saved


def test_coverage_exception_closes_automatically_after_same_cash_gets_evidence():
    from app.services.unified_finance_cases import plan_cases
    raw = source(alipay_flows=[flow(reconciliation_type='future_new_type')])
    before = build_snapshot(source=raw); result = calculate(before)
    first = plan_cases({}, before, result, batch_id=1, observed_at='2026-07-31T12:00:00+08:00')
    case = next(r for r in first['cases'].values() if r['code'] == 'cash_outflow_coverage_unresolved')
    assert case['source_id'] == 'alipay:1'
    raw['tables']['alipay_flows'][0]['reconciliation_type'] = 'ai_software'
    after = build_snapshot(source=raw)
    second = plan_cases(first, after, calculate(after), batch_id=2, observed_at='2026-07-31T13:00:00+08:00')
    assert second['cases'][case['id']]['state'] == 'resolved'


@pytest.mark.parametrize('code', ['ai_software', 'parts', 'aftersales', 'packing_payment'])
def test_reserve_is_counted_once_and_remains_distinct_from_verified_cost(code):
    result = calculate(build_snapshot(source=source(alipay_flows=[flow(reconciliation_type=code)])))
    row = result['datasets']['cash_treatment'][0]
    assert row['reserved_cents'] == (15000 if code == 'ai_software' else 0)
    assert row['pending_cents'] == (0 if code == 'ai_software' else 15000)
    assert row['excess_cents'] == 0
    assert row['needs_review']
    check = next(c for c in result['datasets']['checks'] if c['id'].startswith('outflow-coverage:'))
    assert check['passed'] == (code == 'ai_software')
    assert check['coverage_equation_balanced']


@pytest.mark.parametrize('code', ['internal_transfer', 'deposit', 'platform_deposit'])
def test_nonexpense_principal_is_not_added_as_profit_cost(code):
    result = calculate(build_snapshot(source=source(alipay_flows=[flow(reconciliation_type=code)])))
    row = result['datasets']['cash_treatment'][0]
    assert row['noncost_cents'] == 15000
    assert row['allocated_cents'] == row['reserved_cents'] == row['pending_cents'] == 0
    assert result['datasets']['components'] == []


def test_claimed_marker_alone_is_not_payment_evidence():
    n = {'cash_events': [{'id': 'C', 'amount_cents': -100, 'account_id': 'A', 'date': '2026-07-01',
                         'source_category': 'factory_payment'}], 'claimed_expense_flows': ['C']}
    rows, checks = outflow_audit(n, {'datasets': {}})
    assert rows[0]['pending_cents'] == 100
    assert checks[0]['passed'] is False


def test_partial_allocation_and_duplicate_allocation_are_not_hidden():
    n = {'cash_events': [{'id': 'C', 'amount_cents': -100, 'account_id': 'A', 'date': '2026-07-01'}],
         'payments': [{'id': 'P', 'cash_event_id': 'C'}],
         'allocations': [{'id': 'a', 'payment_id': 'P', 'component_id': 'cost', 'amount_cents': 60}]}
    result = {'datasets': {'components': [{'id': 'cost', 'paid_cents': 120}]}}
    rows, checks = outflow_audit(n, result)
    assert rows[0]['allocated_cents'] == 60 and rows[0]['pending_cents'] == 40
    assert not checks[0]['passed']
    n['allocations'].append({**n['allocations'][0], 'id': 'b'})
    rows, checks = outflow_audit(n, result)
    assert rows[0]['excess_cents'] == 20
    assert not checks[0]['passed'] and checks[0]['coverage_equation_balanced']


def test_existing_clearing_plus_reserved_remainder_balances_without_reposting():
    n = {'cash_events': [{'id': 'C', 'amount_cents': -100, 'account_id': 'A', 'date': '2026-07-01'}],
         'payments': [{'id': 'P', 'cash_event_id': 'C'}],
         'allocations': [{'id': 'a', 'payment_id': 'P', 'component_id': 'rest', 'amount_cents': 30}],
         'components': [{'id': 'rest', 'source_basis': {'management_reserve': True}}],
         'period_expense_candidates': [{'id': 'cleared', 'cash_event_id': 'C', 'amount_cents': 70,
                                       'deduplication_confirmed': True}]}
    rows, checks = outflow_audit(n, {'datasets': {'components': [{'id': 'rest', 'paid_cents': 30}]}})
    assert (rows[0]['cleared_cents'], rows[0]['reserved_cents'], rows[0]['pending_cents']) == (70, 30, 0)
    assert checks[0]['passed']


def test_rules_and_cash_have_one_existing_table_each_and_preserve_incoming_rows():
    snapshot = build_snapshot(source=source(alipay_flows=[flow(), flow(id=2, transaction_no='IN', amount='200')]))
    result = calculate(snapshot)
    projected = foundation_rows(snapshot, result, 'B')
    assert len(projected['foundation_24']) == len(RULES)
    assert len(projected['foundation_02']) == 2
    assert all(r['处理结果'] for r in projected['foundation_24'])
    specs = {r['table_key']: r for r in get_catalog()['support_tables']}
    assert specs['foundation_24']['dataset'] == 'classification_rules'
    assert specs['foundation_02']['dataset'] == 'cash_treatment'


def test_each_month_and_account_gets_its_own_coverage_check():
    flows = [flow(id=i, transaction_no=str(i), reconciliation_type='ai_software',
                  transaction_time=f'2026-{month}-01', account=account)
             for i, (month, account) in enumerate([('06', 'A'), ('07', 'A'), ('07', 'B')], 1)]
    result = calculate(build_snapshot(source=source(alipay_flows=flows)))
    checks = [r for r in result['datasets']['checks'] if r['id'].startswith('outflow-coverage:')]
    assert len(checks) == 3
    assert all(r['amount_cents'] == 15000 and r['coverage_equation_balanced'] for r in checks)


def test_prefixed_aftersales_uses_exact_original_order_and_payment_once_across_months():
    oid = '3308577528169000998'
    raw = source(orders=[order(order_no=oid)], alipay_flows=[flow(reconciliation_type='aftersales', amount='-30.38')],
        after_sales=[{'id': 1, 'platform_order_no': 'T200P' + oid, 'direct_compensation': '30.38', 'alipay_flow_no': 'TX1'}])
    n = build_snapshot(source=raw)['normalized']; r = calculate({'as_of': '2026-07-31', 'months': ['2026-06','2026-07'], 'normalized': n})
    costs = [c for c in r['datasets']['components'] if c['category'] == 'aftersales']
    assert len(costs) == 1
    assert costs[0]['month'] == '2026-06'
    assert costs[0]['cost_cents'] == costs[0]['actual_cents'] == costs[0]['paid_cents'] == 3038
    assert r['datasets']['cash_treatment'][0]['allocated_cents'] == 3038
    assert not any(c['category'] == '待核归属预留' for c in n['components'])


@pytest.mark.parametrize('change', [{'alipay_flow_no': 'wrong'}, {'second_visit_fee': '3'}, {'platform_order_no': 'T200P9999999999999'}])
def test_prefixed_identity_cannot_guess_payment_or_split(change):
    oid = '3308577528169000998'
    raw = source(orders=[order(order_no=oid)], alipay_flows=[flow(reconciliation_type='aftersales', amount='-30.38')],
        after_sales=[{'id': 1, 'platform_order_no': 'T200P' + oid, 'direct_compensation': '30.38', 'alipay_flow_no': 'TX1', **change}])
    n = build_snapshot(source=raw)['normalized']
    assert not any(c['category'] == 'aftersales' for c in n['components'])
    assert any(c['amount_cents'] == 3038 and not c.get('deduplication_confirmed') for c in n['period_expense_candidates'])


def test_prefixed_record_must_not_reclassify_customer_refund_as_aftersales_cost():
    oid = '3308577528169000998'
    raw = source(orders=[order(order_no=oid)], alipay_flows=[flow(reconciliation_type='refund', amount='-30.38')],
        after_sales=[{'id': 1, 'platform_order_no': 'T200P' + oid, 'direct_compensation': '30.38', 'alipay_flow_no': 'TX1'}])
    n = build_snapshot(source=raw)['normalized']
    assert not any(c['category'] == 'aftersales' for c in n['components'])


def test_mirrored_order_settlement_requires_exact_import_identity_and_consumed_evidence():
    f = flow(account='企业号', amount='-0.13', balance='99.87', related_order_no='T200P1234567890123')
    key = f"{f['account']}:{f['transaction_no']}:{f['transaction_type']}:{f['amount']}:{f['balance']}"
    s = {'id': 7, 'pay_no': 'ali:' + md5(key.encode()).hexdigest(), 'order_no': '1234567890123',
         'expense': '0.13', 'income': '0.00', 'settle_time': f['transaction_time']}
    snap = {'tables': {'alipay_flows': [f], 'order_settlements': [s]}, 'normalized': {'receivables': [
        {'id': 'R', 'order_id': '1234567890123', 'received_cents': 9987, 'evidence': {'source_ids': ['order_settlements:7']}}]}}
    result = {'datasets': {'receivables': [{'id': 'R', 'received_cents': 9987}]}}
    assert settlement_cash_links(snap, result)['alipay:1']['amount_cents'] == 13
    s['expense'] = '0.12'
    assert settlement_cash_links(snap, result) == {}
    s['expense'] = '0.13'
    result['datasets']['receivables'][0]['received_cents'] = None
    assert settlement_cash_links(snap, result) == {}


def test_budget_funding_is_not_mislabeled_as_current_expense_or_reserve():
    n = {'cash_events': [{'id': 'C', 'amount_cents': -100, 'account_id': 'A', 'date': '2026-07-01'}],
         'budgets': [{'id': 'budget', 'fund_cash_event_ids': ['C']}]}
    rows, checks = outflow_audit(n, {'datasets': {'budgets': [{'id': 'budget', 'funded_cents': 100,
        'refunded_cents': 50, 'reserve_cents': 50}]}})
    assert rows[0]['budget_cents'] == 100
    assert rows[0]['reserved_cents'] == rows[0]['pending_cents'] == 0
    assert checks[0]['coverage_equation_balanced']
    n['gaps'] = [{'id': 'voucher_use_unverified:C', 'code': 'voucher_use_unverified'}]
    rows, _ = outflow_audit(n, {'datasets': {'budgets': [{'id': 'budget', 'funded_cents': 100}]}})
    assert rows[0]['needs_review']


def direct_refund_evidence():
    raw = flow(account='企业号', amount='-100', reconciliation_type='refund',
               platform_order_no='O1', transaction_type='交易退款')
    event = {'id': 'alipay:1', 'source_id': 'alipay_flows:1', 'amount_cents': -10000,
             'account_id': 'account:企业号', 'source_category': 'refund', 'date': '2026-07-02'}
    receipt = {'id': 'R', 'order_id': 'O1', 'received_cents': 90000,
               'evidence': {'source_ids': ['alipay_flows:1']}}
    return {'tables': {'alipay_flows': [raw]}, 'normalized': {
        'cash_events': [event], 'receivables': [receipt]}}, {
        'datasets': {'receivables': [deepcopy(receipt)]}}


def test_direct_consumed_refund_clears_coverage_without_creating_expense():
    snapshot, result = direct_refund_evidence()
    saved = deepcopy((snapshot, result))
    links = settlement_cash_links(snapshot, result)
    rows, checks = outflow_audit(snapshot['normalized'], result, settlement_links=links)
    assert rows[0]['settled_cents'] == 10000 and rows[0]['pending_cents'] == 0
    assert not rows[0]['needs_review'] and not rows[0]['issues']
    assert rows[0]['allocated_cents'] == rows[0]['cleared_cents'] == 0
    assert checks[0]['passed']
    assert (snapshot, result) == saved


@pytest.mark.parametrize('bad', ['other_order', 'other_account', 'other_category', 'positive',
    'amount_changed', 'missing_event', 'duplicate_flow', 'duplicate_event', 'multiple_owners',
    'unconsumed', 'unknown_receipt', 'different_receipt'])
def test_direct_refund_requires_unique_consumed_original_and_matching_cash(bad):
    snapshot, result = direct_refund_evidence()
    row = snapshot['tables']['alipay_flows'][0]
    normalized = snapshot['normalized']
    if bad == 'other_order': row['platform_order_no'] = 'O2'
    elif bad == 'other_account': row['account'] = '主力号'
    elif bad == 'other_category': row['reconciliation_type'] = 'aftersales'
    elif bad == 'positive': row['amount'] = '100'
    elif bad == 'amount_changed': normalized['cash_events'][0]['amount_cents'] = -9999
    elif bad == 'missing_event': normalized['cash_events'] = []
    elif bad == 'duplicate_flow': snapshot['tables']['alipay_flows'].append(deepcopy(row))
    elif bad == 'duplicate_event': normalized['cash_events'].append(deepcopy(normalized['cash_events'][0]))
    elif bad == 'multiple_owners':
        r = {**normalized['receivables'][0], 'id': 'R2', 'order_id': 'O2'}
        normalized['receivables'].append(r)
        result['datasets']['receivables'].append(deepcopy(r))
    elif bad == 'unconsumed': normalized['receivables'][0]['evidence']['source_ids'] = []
    elif bad == 'unknown_receipt': result['datasets']['receivables'][0]['received_cents'] = None
    elif bad == 'different_receipt': result['datasets']['receivables'][0]['received_cents'] = 99999
    assert settlement_cash_links(snapshot, result) == {}


def test_full_source_cross_month_refund_coverage_does_not_change_financial_totals(monkeypatch):
    import app.services.unified_finance_classification as module
    oid = '3308577528169000998'
    raw = source(orders=[order(order_no=oid, refund_amount='100')], alipay_flows=[
        flow(id=1, account='企业号', platform_order_no=oid, amount='1000', transaction_no='RECEIPT',
             transaction_type='交易付款', reconciliation_type='customer_payment', transaction_time='2026-06-02T10:00:00+08:00'),
        flow(id=2, account='企业号', platform_order_no=oid, amount='-100', transaction_no='REFUND',
             transaction_type='交易退款', reconciliation_type='refund')])
    saved = deepcopy(raw)
    snapshot = build_snapshot(source=raw)
    after = calculate(snapshot)
    with monkeypatch.context() as m:
        m.setattr(module, 'settlement_cash_links', lambda *args: {})
        before = calculate(snapshot)
    assert after['totals'] == before['totals']
    for key in ('months', 'components', 'cash_events', 'accounts', 'receivables'):
        assert after['datasets'].get(key) == before['datasets'].get(key)
    row = next(r for r in after['datasets']['cash_treatment'] if r['id'] == 'alipay:2')
    assert row['settled_cents'] == 10000 and row['pending_cents'] == 0
    assert not any(e['code'] == 'cash_outflow_coverage_unresolved' and e['source_id'] == 'alipay:2'
                   for e in after['datasets']['exceptions'])
    assert raw == saved
