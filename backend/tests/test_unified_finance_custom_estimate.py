from copy import deepcopy

import pytest

from app.services.unified_finance_source import build_snapshot
from app.services.unified_finance_engine import calculate
from app.services.unified_finance_price_formulas import build_price_rows, expected_price_values


def raw_order(**changes):
    return dict({'id': 13859, 'order_no': '3316400114216008964', 'order_date': '2026-09-07',
        'status': 'completed', 'sku': '大件家具定制', 'qty': 1, 'is_custom': False,
        'paid_amount': '5940', 'refund_amount': '5940',
        'seller_memo': '200*90纯白岩板餐桌，开始制作', 'theoretical_cost': None,
        'wood_cost_est': None, 'est_parts': None, 'est_packing': '150',
        'est_logistics': '300', 'est_install': '80'}, **changes)


def snapshot(order=None, **tables):
    return build_snapshot(source={'observed_at': '2026-12-05T00:00:00+08:00',
        'tables': {'orders': [order or raw_order()], **tables}, 'settings': []}, as_of='2026-12-05')


def whole(snap):
    return next(c for c in snap['normalized']['components'] if c['category'] == 'unallocated_product_cost')


class Calc:
    batch = 'B'
    def base_row(self, item):
        return {'记录编号': self.batch + ':' + item['id'], '订单编号': item.get('order_id', ''), '批次': self.batch}


@pytest.mark.parametrize('paid,qty,expected', [('5940', 1, 504900), ('8580', 3, 729300), ('1500.10', 2, 127508), ('1500.30', 1, 127526)])
def test_missing_custom_cost_uses_whole_order_rule_not_quantity_or_refund(paid, qty, expected):
    o = raw_order(paid_amount=paid, qty=qty)
    before = deepcopy(o)
    snap = snapshot(o)
    assert o == before
    c = whole(snap)
    assert c['estimate_cents'] == expected
    assert c['actuals'] == []
    assert snap['normalized']['orders'][0]['is_custom'] is True
    assert snap['tables']['orders'][0]['is_custom'] is False
    assert c['quantity'] == 1
    assert not any(c['category'] in {'wood', 'parts', 'packing', 'logistics', 'install'}
                   for c in snap['normalized']['components'])
    result = calculate(snap)
    row = next(r for r in result['datasets']['components'] if r['id'] == c['id'])
    assert row['cost_cents'] == expected
    assert row['actual_cents'] == 0
    calc = Calc()
    inputs = build_price_rows(calc, result, snap)['calculation_07']
    custom = next(r for r in inputs if 'custom_whole' in r['原标识'])
    assert '×85%' in custom['公式说明']
    assert '核算分' not in custom
    assert expected_price_values(calc, result)['calculation_07'][custom['记录编号']]['核算分'] == expected
    assert snap == build_snapshot(source=snap, as_of='2026-12-05')


@pytest.mark.parametrize('change', [
    {'sku': '普通桌', 'product_name': '全屋定制'}, {'theoretical_cost': '0'},
    {'theoretical_cost': '100'}, {'wood_cost_est': '100'}, {'est_parts': '100'},
    {'seller_memo': '成本80%'}, {'buyer_message': '成本为1000'},
    {'remark': '插座两个'}, {'seller_memo': '尾款'}, {'custom_surcharge': '50'},
    {'paid_amount': '100'}, {'paid_amount': '-1'}, {'paid_amount': 'NaN'},
    {'paid_amount': '1500.001'}, {'status': 'cancelled'},
])
def test_fallback_does_not_override_existing_cost_specific_rule_or_nonproduct(change):
    snap = snapshot(raw_order(**change))
    assert not any('custom_whole' in f['id'] for f in snap['normalized']['price_formula_rows'])


def test_partial_actual_not_added_to_whole_estimate_or_misrepresented_as_complete():
    snap = snapshot(raw_order(actual_cost='5500', actual_logistics='320'))
    c = whole(snap)
    assert c['estimate_cents'] == 504900
    assert c['conservative_cents'] == 605000  # 5500+320+150+80, not +5049
    assert not c['actuals']
    assert len(snap['normalized']['actual_cost_evidence']) == 2
    assert next(r for r in calculate(snap)['datasets']['components'] if r['id'] == c['id'])['cost_cents'] == 605000


@pytest.mark.parametrize('child_sku,applies', [('小件家具定制', True), ('标准餐椅', False), ('', False)])
def test_imported_children_must_all_be_generic_custom_furniture(child_sku, applies):
    snap = snapshot(raw_order(paid_amount='8580', qty=3), order_details=[
        {'id': 1, 'source': 'import', 'order_no': '3316400114216008964', 'sku_name': '大件家具定制', 'qty': 1, 'amount': '5940'},
        {'id': 2, 'source': 'import', 'order_no': '3316400114216008964', 'sku_name': child_sku, 'qty': 2, 'amount': '2640'}])
    assert any('custom_whole' in f['id'] for f in snap['normalized']['price_formula_rows']) is applies
    if applies:
        assert whole(snap)['estimate_cents'] == 729300


@pytest.mark.parametrize('child_amount,applies', [('2640', True), ('2600', False)])
def test_real_import_parent_summary_is_ignored_only_when_child_receipts_close(child_amount, applies):
    oid = '3316400114216008964'
    snap = snapshot(raw_order(paid_amount='8580', qty=3), order_details=[
        {'id': 1, 'source': 'import', 'order_no': oid, 'sub_order_no': oid, 'sku_name': None, 'qty': 3, 'amount': '8580'},
        {'id': 2, 'source': 'import', 'order_no': oid, 'sub_order_no': 'child1', 'sku_name': '大件家具定制', 'qty': 1, 'amount': '5940'},
        {'id': 3, 'source': 'import', 'order_no': oid, 'sub_order_no': 'child2', 'sku_name': '小件家具定制', 'qty': 2, 'amount': child_amount}])
    assert any('custom_whole' in f['id'] for f in snap['normalized']['price_formula_rows']) is applies
    if applies:
        assert whole(snap)['estimate_cents'] == 729300


def test_confirmed_physical_return_is_processed_before_custom_fallback():
    snap = snapshot(after_sales=[{'platform_order_no': '3316400114216008964', 'second_inbound_confirmed': '已确认'}])
    assert not any('custom_whole' in f['id'] for f in snap['normalized']['price_formula_rows'])


def test_later_precise_full_cost_replaces_fallback_without_touching_original_snapshot():
    original = snapshot()
    later = snapshot(raw_order(theoretical_cost='4000', wood_cost_est='3000', est_parts='500',
        est_packing='100', est_logistics='300', est_install='100', is_custom=True))
    assert whole(original)['estimate_cents'] == 504900
    assert not any(c['category'] == 'unallocated_product_cost' for c in later['normalized']['components'])
    physical = [c for c in later['normalized']['components'] if c['category'] in {'wood','parts','packing','logistics','install'}]
    assert sum(c['estimate_cents'] for c in physical) == 400000


def test_cent_rounding_matches_existing_erp_rule_for_all_cent_remainders():
    from decimal import Decimal
    from types import SimpleNamespace
    from app.services.custom_order_reconcile_service import fallback_85
    from app.services.unified_finance_custom_estimate import missing_custom_formula
    facts = []
    for cents in range(150000, 150100):
        paid = Decimal(cents) / 100
        o = raw_order(paid_amount=str(paid))
        f = missing_custom_formula(o, str(cents), '2026-09', {}, {'wood': None, 'parts': None})
        assert f['amount_cents'] == int(fallback_85(SimpleNamespace(paid_amount=paid))['cost'] * 100)
        facts.append(f)
    calc = Calc()
    build_price_rows(calc, {}, {'normalized': {'price_formula_rows': facts}})
    expected = expected_price_values(calc, {})['calculation_07']
    assert all(expected['B:' + f['id']]['核算分'] == f['amount_cents'] for f in facts)


def test_real_model_snapshot_keeps_original_fields_null_and_generic_sku_intact(db_session):
    from datetime import date
    from decimal import Decimal
    from sqlalchemy import event
    from app.models.order import Order
    o = Order(platform='淘宝', order_no='5127630518023098708', order_date=date(2026, 11, 30),
        sku='大件家具定制', qty=3, status='completed', is_custom=False,
        paid_amount=Decimal('8580'), refund_amount=Decimal('0'))
    db_session.add(o)
    db_session.commit()
    statements = []
    def observe(conn, cursor, statement, params, context, many):
        statements.append(statement.strip().split()[0].upper())
    event.listen(db_session.bind, 'before_cursor_execute', observe)
    try:
        snap = build_snapshot(db_session, as_of='2026-12-05')
        assert whole(snap)['estimate_cents'] == 729300
        db_session.refresh(o)
        assert o.theoretical_cost is None and o.actual_cost is None and not o.is_custom
        assert not set(statements) & {'INSERT', 'UPDATE', 'DELETE'}
    finally:
        event.remove(db_session.bind, 'before_cursor_execute', observe)


def test_confirmed_whole_actual_replaces_estimate_and_later_payment_only_clears():
    snap = snapshot(raw_order(refund_amount='0'))
    c = whole(snap)
    c['actuals'] = [{'id': 'invoice-total', 'start': 0, 'quantity': 1,
        'amount_cents': 480000, 'final': True, 'evidence': {'source': 'whole-order-invoice'}}]
    n = snap['normalized']
    n['cash_events'] = [{'id': 'cash1', 'date': '2026-11-30', 'account_id': 'bank',
        'amount_cents': -480000, 'kind': 'expense'}]
    n['payments'] = [{'id': 'p1', 'cash_event_id': 'cash1', 'refund_cash_event_ids': []}]
    n['allocations'] = [{'id': 'a1', 'payment_id': 'p1', 'component_id': c['id'], 'amount_cents': 480000}]
    result = calculate(snap)
    row = next(r for r in result['datasets']['components'] if r['id'] == c['id'])
    assert row['month'] == '2026-09'
    assert row['cost_cents'] == row['actual_cents'] == row['paid_cents'] == 480000
    assert row['reserve_cents'] == 0
    from app.services.unified_finance_cost_tables import attach, build_rows
    attach(result, snap)
    rows = build_rows(Calc(), result)['coverage_pending']
    custom = next(r for r in rows if r['费用项目'] == '定制整单预估')
    assert '×85%' in custom['覆盖依据']
