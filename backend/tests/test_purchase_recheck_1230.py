from datetime import date, datetime
from decimal import Decimal
import pytest
from app.models.finance import AlipayFlow
from app.models.order import PartPurchase
from app.services.reconciliation_service import run_purchase_payment


@pytest.mark.parametrize('mode', ['valid', 'partial', 'wrong_supplier', 'separate_flow', 'shared_reference'])
def test_legacy_and_shadow_share_purchase_mirror_evidence(db_session, mode):
    day = date(2026, 6, 25)
    tx = 'test-transaction'
    rows = []
    for i, (kind, money, order) in enumerate([
            ('配件采购(已知供应商)', 2640, None), ('岩板纸单逐单已付', 220, 'O1'),
            ('岩板纸单待分配', 2419 if mode == 'partial' else 2420, None)]):
        rows.append(PartPurchase(purchase_no=f'P{i}', purchase_type=kind, supplier='供应商',
            purchase_date=day, payment_date=day, material_code='S', material_name='岩板',
            payment_method='支付宝', payment_status='paid', alipay_flow_no=tx, qty=1,
            related_order_no=order, amount=money, total_amount=money, unit_price=money))
    rows[0].remark = '支付宝流水备注（原文）：岩板原款'
    if mode == 'wrong_supplier':
        rows[1].supplier = '另一供应商'
    if mode == 'separate_flow':
        rows[2].alipay_flow_no = 'other'
    if mode == 'shared_reference':
        rows[0].related_order_no = 'O1'
    db_session.add_all(rows)
    db_session.add(AlipayFlow(account='主力号', counterparty='供应商', transaction_no=tx,
        transaction_time=datetime(2026, 6, 25, 11), transaction_type='即时到账交易',
        balance=0, amount=-2640, remark='岩板原款'))
    db_session.flush()
    r = run_purchase_payment(db_session, record_exceptions=False)
    m = next(x for x in r.diffs if x.key == '2026-06')
    assert m.actual == Decimal('2640')
    assert (m.expected == m.actual) == (mode == 'valid')
    assert any('不再叠加' in s for s in m.related_records) == (mode == 'valid')
    assert db_session.query(PartPurchase).count() == 3
