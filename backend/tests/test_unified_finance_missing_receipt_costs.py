"""Missing sales amounts must not hide independent, evidenced costs."""
from copy import deepcopy

import pytest

from app.services.unified_finance_source import build_snapshot
from app.services.unified_finance_engine import calculate
from app.services.unified_finance_formulas import FormulaCalculation


def source(paid=None, refund=None):
    return {'observed_at': '2026-12-05T00:00:00+08:00', 'tables': {'orders': [{
        'id': 1, 'order_no': 'XHS1', 'order_date': '2026-11-11', 'status': 'paid',
        'platform': '小红书', 'is_custom': True, 'qty': 1,
        'paid_amount': paid, 'refund_amount': refund,
        'wood_cost_est': '1400', 'est_parts': '240', 'est_packing': '170',
        'est_logistics': '280', 'est_install': '80', 'theoretical_cost': '2026.32',
    }]}, 'settings': []}


def run(raw):
    snap = build_snapshot(source=raw, as_of='2026-12-05')
    return snap, calculate(snap)


def physical(result):
    return {r['category']: r['cost_cents'] for r in result['datasets']['components']
            if r['order_id'] == 'XHS1' and r['category'] in ('wood','parts','packing','logistics','install')}


def test_missing_receipt_preserves_five_costs_without_inventing_income():
    raw = source(); original = deepcopy(raw)
    snap, result = run(raw)
    assert raw == original and snap['tables']['orders'] == raw['tables']['orders']
    assert physical(result) == {'wood':140000,'parts':24000,'packing':17000,'logistics':28000,'install':8000}
    order = result['datasets']['orders'][0]
    assert order['gross_cents'] is order['revenue_cents'] is order['profit_cents'] is None
    errors = result['datasets']['exceptions']
    assert sum(e['code']=='missing_order_receipt' for e in errors) == 1
    assert not any(e['code']=='invalid_fee_rate' for e in errors)
    assert sum(e['code']=='missing_fee_base' for e in errors) == 2
    assert not result['can_publish']
    inputs = FormulaCalculation(None, 'test').write_inputs(result, write=False)
    assert inputs['foundation_04']['records'][0]['原收入分'] is None
    assert inputs['calculation_02']['records'][0]['原收入依据已知'] == 0


def test_later_receipt_reuses_existing_components_instead_of_adding_cost_again():
    _, unknown = run(source())
    _, known = run(source('3500'))
    assert physical(known) == physical(unknown)
    assert len(known['datasets']['components']) == len(unknown['datasets']['components'])
    assert known['datasets']['orders'][0]['gross_cents'] == 350000
    assert not any(e['code'] in ('missing_order_receipt','missing_fee_base') for e in known['datasets']['exceptions'])


def test_refund_without_original_receipt_keeps_refund_and_costs_unresolved():
    _, result = run(source(refund='100'))
    assert result['datasets']['refunds'][0]['amount_cents'] == 10000
    assert result['datasets']['orders'][0]['revenue_cents'] is None
    assert sum(physical(result).values()) == 217000


@pytest.mark.parametrize('status', ['cancelled','closed','pending_payment'])
def test_inactive_order_keeps_existing_exclusion(status):
    raw=source();raw['tables']['orders'][0]['status']=status
    _, result=run(raw)
    assert not result['datasets']['orders']
    assert not physical(result)


def test_unmarked_invalid_normalized_gross_is_not_accepted_as_unknown_order():
    snap={'batch_id':'bad','as_of':'2026-12-05','months':['2026-11'],
          'normalized':{'orders':[{'id':'bad','month':'2026-11','gross_cents':None}]}}
    result=calculate(snap)
    assert not result['datasets']['orders']
    assert any(e['code']=='invalid_order' for e in result['datasets']['exceptions'])


def test_unknown_sale_allows_exact_actual_cost_and_payment_to_replace_estimate_once():
    from tests.test_unified_finance_engine import snapshot, order, component, actual, account, cash, payment, allocation
    o=order(gross=None);o['receipt_amount_unknown']=True
    value=snapshot(orders=[o],components=[component(actuals=[actual(amount=8000)])],
        accounts=[account()],cash_events=[cash(amount=-8000)],payments=[payment()],
        allocations=[allocation(amount=8000)])
    result=calculate(value)
    c=result['datasets']['components'][0]
    assert c['cost_cents']==8000 and c['paid_cents']==8000 and c['outstanding_cents']==0
    assert result['datasets']['orders'][0]['cost_cents']==8000
    assert result['datasets']['orders'][0]['gross_cents'] is None
    assert result['datasets']['orders'][0]['profit_cents'] is None
    assert len(result['datasets']['cash_events'])==1
