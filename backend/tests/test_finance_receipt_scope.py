from datetime import date, datetime
from decimal import Decimal

import pytest

from app.models.finance import AlipayFlow
from app.models.order import Order
from app.services import alipay_amount_match_service as amounts
from app.services import alipay_backfill_service as reverse


def setup_flow(db, amt=88, kind=None, memo=None, txn="A", day=1, **kwargs):
    r = AlipayFlow(account="主力号", transaction_no=txn, transaction_time=datetime(2026, 6, day),
                   amount=Decimal(amt), reconciliation_type=kind, remark=memo, **kwargs)
    db.add(r)
    db.flush()
    return r


def setup_order(db, no="1234567890123456789", status="signed"):
    o = Order(order_no=no, platform="淘宝", status=status, paid_amount=Decimal(88), order_date=date(2026, 6, 1))
    db.add(o)
    db.flush()
    return o


@pytest.mark.parametrize("kind,memo,amt", [
    ("refund_in", None, 88), ("internal_transfer", None, 88), ("pending_review", None, 88),
    (None, "提现-实时提现", 88), (None, "退款-P2026", 88), (None, "转账", 88),
    ("logistics", None, -88), ("aftersales", None, -88), ("customer_payment", "退款", 88),
])
def test_not_receipt(db_session, kind, memo, amt):
    o = setup_order(db_session)
    f = setup_flow(db_session, amt, kind, memo, related_order_no=o.order_no)
    assert amounts.match(db_session).linked_flow_no == 0
    assert reverse.backfill(db_session).filled_flow_no == 0
    assert not o.alipay_flow_no and f.reconciliation_status != "matched"


@pytest.mark.parametrize("case", ["date", "other_order", "duplicate", "cancelled", "used", "conflict"])
def test_amount_guard(db_session, case):
    db = db_session
    o = setup_order(db, status="cancelled" if case == "cancelled" else "signed")
    f = setup_flow(db, day=29 if case == "date" else 1)
    if case in ("other_order", "used"):
        other = setup_order(db, "other")
        if case == "used":
            other.alipay_flow_no = f.transaction_no
            db.flush()
    if case == "duplicate":
        setup_flow(db, -88)
    if case == "conflict":
        f.platform_order_no = "different"
        db.flush()
    assert amounts.match(db).linked_flow_no == 0
    assert not o.alipay_flow_no and f.reconciliation_status != "matched"

def test_embedded_order_cannot_be_reassigned_by_price(db_session):
    o = setup_order(db_session)
    f = setup_flow(db_session, related_order_no="T200P9844444444444444444")
    assert amounts.match(db_session).linked_flow_no == 0
    assert not o.alipay_flow_no and f.reconciliation_status != "matched"
