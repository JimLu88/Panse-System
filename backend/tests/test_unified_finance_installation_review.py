from copy import deepcopy
from datetime import datetime

import pytest

from app.models.finance import WanshifuOrder
from app.models.order import Order
from app.services.unified_finance_settlement_evidence import installation_match_reviews, service_bills
from app.services.wanshifu_order_service import review_match
from tests.test_unified_finance_settlement_evidence import order, source, flow, component
from app.services.unified_finance_source import build_snapshot
from app.services.unified_finance_engine import calculate


def reviewed_source(**tables):
    from app.services.unified_finance_source import _jsonable
    from app.services.unified_finance_settlement_evidence import _installation_identity
    raw = source(**tables)
    reviews = installation_match_reviews(tables)
    clean = _jsonable(tables)
    orders = {r['order_no']: r for r in clean.get('orders', [])}
    raw['installation_match_evidence'] = {str(r['id']): {
        'review': reviews[str(r['id'])], 'source_sha256': _installation_identity(r, orders.get(r.get('matched_order_no')))}
        for r in clean.get('wanshifu_orders', [])}
    return raw


def bill(**changes):
    return dict(id=218, matched_order_no='O1', match_method='phone_full',
        status='交易成功', customer_phone='13800000000', net_amount='428',
        created_time='2026-07-01T10:00:00+08:00', finished_time='2026-07-02T10:00:00+08:00', **changes)


@pytest.mark.parametrize('change', [
    {'created_time': '2026-03-01'}, {'customer_phone': '13900000000'},
    {'created_time': 'invalid', 'finished_time': None},
])
def test_suspicious_binding_preserves_money_and_does_not_confirm_actual(change):
    row = bill()
    row.update(change)
    raw = reviewed_source(orders=[order(actual_install='428', customer_phone='13800000000')],
        wanshifu_orders=[row], alipay_flows=[flow(amount='-428', reconciliation_type='install')])
    before = deepcopy(raw)
    snapshot = build_snapshot(source=raw)
    result = calculate(snapshot)
    cost = component(result, 'install')
    assert cost['cost_cents'] == 42800  # Preserve the larger saved amount, never erase a real fee.
    assert all(not e['coverage_confirmed'] for e in snapshot['normalized']['actual_cost_evidence'])
    gap = next(g for g in snapshot['normalized']['gaps'] if g['code'] == 'installation_order_match_review')
    assert gap['observed_amount_cents'] == 42800 and gap['reserve_cents'] is None
    assert snapshot['normalized']['cash_events'][0]['amount_cents'] == -42800
    assert raw == before


@pytest.mark.parametrize('method,state', [
    ('manual', 'explicit_reference'), ('remark', 'explicit_reference'),
    (None, 'legacy_preserved'), ('phone_full', 'verified_auto')])
def test_frozen_review_matches_real_model_review(method, state):
    raw_order = order(customer_phone='13800000000')
    row = bill()
    row['match_method'] = method
    tables = {'orders': [raw_order], 'wanshifu_orders': [row]}
    orm_order = Order(**{**raw_order, 'order_date': datetime.fromisoformat(raw_order['order_date']).date()})
    orm_bill = WanshifuOrder(**{**row, 'created_time': datetime.fromisoformat(row['created_time']),
        'finished_time': datetime.fromisoformat(row['finished_time'])})
    review = installation_match_reviews(tables)['218']
    assert review == review_match(orm_bill, orm_order)
    assert review['state'] == state
    assert service_bills(tables, '2026-07-31')[('O1', 'install')] == [(42800, 'wanshifu_orders:218')]


def test_cancelled_order_binding_cannot_prove_actual_but_keeps_saved_fee():
    raw = reviewed_source(orders=[order(status='cancelled', actual_install='428', customer_phone='13800000000')],
        wanshifu_orders=[bill()])
    snapshot = build_snapshot(source=raw)
    assert not service_bills(raw['tables'], '2026-07-31')
    assert any(g['code'] == 'installation_order_match_review' for g in snapshot['normalized']['gaps'])
    assert any(c['estimate_cents'] == 42800 for c in snapshot['normalized']['components'])


def test_valid_subset_does_not_confirm_whole_amount_with_another_suspect_binding():
    valid, suspect = bill(), bill()
    suspect.update(id=219, customer_phone='13900000000', net_amount='20')
    tables = {'orders': [order(customer_phone='13800000000')], 'wanshifu_orders': [valid, suspect]}
    assert not service_bills(tables, '2026-07-31')


def test_real_source_captures_review_without_contact_fields_and_replays(db_session):
    from sqlalchemy import event
    o = Order(**{**order(customer_phone='13800000000', platform='淘宝'), 'order_date': datetime(2026, 6, 2).date()})
    row = bill()
    w = WanshifuOrder(**{**row, 'created_time': datetime.fromisoformat(row['created_time']),
        'finished_time': datetime.fromisoformat(row['finished_time']), 'wsf_order_no': 'WS218'})
    db_session.add_all([o, w])
    db_session.commit()
    statements = []
    def observe(conn, cursor, statement, params, context, many):
        statements.append(statement.strip().split()[0].upper())
    event.listen(db_session.bind, 'before_cursor_execute', observe)
    try:
        snap = build_snapshot(db_session, as_of='2026-07-31')
        proof = snap['installation_match_evidence']
        assert proof['218']['review']['state'] == 'verified_auto'
        assert 'customer_phone' not in snap['tables']['orders'][0]
        assert 'customer_phone' not in snap['tables']['wanshifu_orders'][0]
        assert installation_match_reviews(snap['tables'], proof)['218']['state'] == 'verified_auto'
        changed = deepcopy(snap)
        changed['tables']['wanshifu_orders'][0]['net_amount'] = '429'
        assert not installation_match_reviews(changed['tables'], proof)['218']['allow_cost_write']
        assert build_snapshot(source=snap)['installation_match_evidence'] == proof
        assert not set(statements) & {'INSERT', 'UPDATE', 'DELETE'}
    finally:
        event.remove(db_session.bind, 'before_cursor_execute', observe)


def test_old_private_snapshot_is_not_mistaken_for_bad_phone_evidence():
    row = bill()
    del row['customer_phone']
    review = installation_match_reviews({'orders': [order()], 'wanshifu_orders': [row]})['218']
    assert review['state'] == 'legacy_snapshot_unreviewed'


@pytest.mark.parametrize('service', ['家具|维修', '家具|更换配件', '家具|保养', '家具|测量', '维修后安装'])
def test_repair_cannot_prove_or_inflate_an_installation(service):
    from app.services.unified_finance_settlement_evidence import verified_service_actual
    row = bill(service_type=service)
    row.update(match_method='manual', net_amount='68')
    tables = {'wanshifu_orders': [row]}
    assert not service_bills(tables, '2026-07-31')
    tables['wanshifu_orders'].append(dict(row, id=219, service_type='家具|安装', net_amount='100'))
    charges = service_bills(tables, '2026-07-31')
    assert verified_service_actual(charges, 'O1', 'install', 10000)['source_ids'] == ['wanshifu_orders:219']
    assert not verified_service_actual(charges, 'O1', 'install', 16800)
    row.update(match_method='name_unique')
    assert charges == service_bills(tables, '2026-07-31')
