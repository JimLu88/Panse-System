from copy import deepcopy

import pytest

from app.services import unified_finance_calculation_center as center
from app.services import unified_finance_historical_expenses as hist
from app.services import unified_finance_parameters as params
from app.services.unified_finance_engine import calculate
from app.services.unified_finance_hash import canonical_digest
from app.services.unified_finance_source import build_snapshot
from tests.test_unified_finance_formula_extensions import calculation
from tests.test_unified_finance_historical_expenses import group_source


def fixture():
    source, ev = group_source(linked=True)
    t = source['tables']
    proof, = ev.pop('historical_groups')
    ev.pop('historical_digest')
    t['alipay_flows'][0]['amount'] = '-30'
    t['alipay_flows'][1]['amount'] = '-120'
    t['refill_records'].append(dict(t['refill_records'][0], id=2, order_no='outside', order_amount='20'))
    t['imported_files'] = [dict(id=9, file_hash='d'*64)]
    proof['principal']['paid_cents'] = 12000
    proof['fee']['paid_cents'] = 3000
    proof.update(members=[[1, 33, 10000, 1500, proof['lines'][0]['order_no']], [2, 34, 2000, 1500, 'outside']],
                 source_sha256='d'*64, source_file_id=9, review='f'*64)
    source['verified_historical_splits'] = {'2': dict(review='f'*64, day=proof['day'], fee=1, cents=12000,
        file=9, source='d'*64, rows=canonical_digest([m[:4] for m in proof['members']]))}
    source['cash_direction_evidence'] = dict(ev, historical_splits=[proof])
    return source, proof


def scope(p, active=True):
    facts = [dict(payment=canonical_digest(p), documents=[p['document_sha256'], p['source_sha256']])]
    docs = dict(facts=facts, digest=params.cost.digest(facts))
    rows = [dict(规则='房租年额（元）', 类型=params.MONEY, 设置='40000', 生效值=4000000, 处理说明='原参数')]
    spec = dict(shape=params.shape(rows))
    row = params.plan_historical_splits(rows, spec, docs)['append']
    with pytest.raises(ValueError):
        params.plan_historical_splits(rows+[row], spec, docs)
    row.update(设置='启用' if active else '暂停', 生效值=int(active))
    verified = params.plan_historical_splits(rows+[row], spec, docs)['verified_spec']
    return params.historical_split_scope({params.SPLIT_PRINCIPAL: row}, verified)


def preview(source, controls, monkeypatch):
    original = hist._reviewed_groups

    def apply(n):
        before = n.master
        n.master = controls
        original(n)
        n.master = before
    monkeypatch.setattr(hist, '_reviewed_groups', apply)
    snap = build_snapshot(source=source)
    return snap, calculate(snap)


def test_split_keeps_remaining_amount_and_fee_separate(monkeypatch):
    source, proof = fixture()
    before = calculate(build_snapshot(source=source))['datasets']
    snap, result = preview(source, scope(proof), monkeypatch)
    data = result['datasets']
    for k in ('orders', 'components', 'payments'):
        assert before[k] == data[k]
    cash = {r['id']: r for r in data['cash_treatment']}
    assert cash['alipay:1']['allocated_cents'] == 3000
    assert cash['alipay:2']['noncost_cents'] == 10000
    assert cash['alipay:2']['needs_review'] and cash['alipay:2']['pending_cents'] == 2000
    row, = data['pending_clearings']
    assert row['pending_cents'] == 2000 and not row['profit_added_cents']
    month, = [r for r in data['category_months'] if r['category'] == '历史本金']
    assert month['pending_cents'] == 2000 and not month['cost_cents']
    calc = calculation()
    rows = center.build_rows(calc, result, snap)
    orig, = [r for r in rows['foundation_25'] if r['原流水关联'] == 'alipay:2']
    line, = [r for r in rows['foundation_12'] if r['原流水关联'] == 'alipay:2']
    assert orig['待核金额分'] - line['账单核销分'] == 2000
    assert center.expected_values(calc, result)['foundation_25'][orig['记录编号']]['复核余款分'] == 2000
    row['pending_cents'] = 0
    with pytest.raises(ValueError, match='历史核销余款'):
        center.build_rows(calc, result, snap)


@pytest.mark.parametrize('case', ['disabled', 'missing', 'evidence', 'reopened', 'document', 'phone', 'fee',
    'stale_line', 'different_order', 'date', 'refund', 'duplicate', 'refund_settlement', 'amount', 'used'])
def test_split_conflict_keeps_full_amount(case, monkeypatch):
    source, proof = fixture()
    t = source['tables']
    controls = scope(proof, case != 'disabled')
    if case == 'missing':
        controls = {}
    if case == 'evidence':
        proof['members'][0][1] += 10
    if case == 'reopened':
        source.pop('verified_historical_splits')
    if case == 'document':
        t['imported_files'][0]['file_hash'] = 'c'*64
    if case == 'phone':
        source['cash_direction_evidence']['documents'].clear()
    if case == 'fee':
        t['alipay_flows'][0]['amount'] = '-29.99'
    if case == 'stale_line':
        t['refill_records'][1]['order_amount'] = '21'
    if case == 'different_order':
        t['refill_records'][1]['order_no'] = 'another'
    if case == 'date':
        t['orders'][0]['order_date'] = '2026-07-02'
    if case == 'refund':
        t['orders'][0]['refund_amount'] = '0.01'
    if case == 'duplicate':
        t['order_settlements'].append(dict(t['order_settlements'][0], id=8, order_no='another'))
    if case == 'refund_settlement':
        t['order_settlements'].append(dict(t['order_settlements'][0], id=8, pay_no='R', entry_type='退款'))
    if case == 'amount':
        t['order_settlements'][0]['income'] = '99.99'
    if case == 'used':
        t['supplier_bill_payments'] = [dict(flow_id=2)]
    snap, result = preview(source, controls, monkeypatch)
    event, = [r for r in result['datasets']['cash_treatment'] if r['id'] == 'alipay:2']
    assert event['needs_review'] and event['pending_cents'] == 12000 and not event['noncost_cents']


def test_split_reused_group_is_rejected(monkeypatch):
    source, proof = fixture()
    source['cash_direction_evidence']['historical_splits'].append(deepcopy(proof))
    with pytest.raises(ValueError, match='historical_group_reused'):
        preview(source, scope(proof), monkeypatch)
