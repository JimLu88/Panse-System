from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest

from app.models.finance import AlipayFlow
from app.models.order import Order
from app.services import reconciliation_service as recon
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

@pytest.mark.parametrize("kind,amount,covered", [("交易付款", 120, True), ("扣款", 5, False),
                                                  ("交易分账", 10, False), ("交易收款", 0, False)])
def test_receipt_basis_shared_with_month_report(db_session, kind, amount, covered):
    from app.models.settlement import OrderSettlement
    from app.services.exception_recheck_service import _has_order_payment_evidence
    from app.api.reports import per_order_reconcile
    db = db_session
    o = setup_order(db)
    o.alipay_flow_no = "待匹配"
    db.add(OrderSettlement(order_no=o.order_no, pay_no="X", entry_type=kind, income=amount))
    db.flush()
    assert _has_order_payment_evidence(db, o) == covered
    report = per_order_reconcile(2026, 6, db)
    assert report["rows"][0]["alipay_covered"] == covered
    assert report["uncovered_count"] == int(not covered)


@pytest.mark.parametrize("case", ["fee", "other", "refund", "internal", "tail", "ambiguous", "foreign_owner"])
def test_amount_and_order_number_do_not_reuse_money(db_session, case):
    from app.services.exception_recheck_service import _has_order_payment_evidence
    db = db_session
    o = setup_order(db)
    ref = o.order_no if case != "tail" else "9999999" + o.order_no[-12:]
    f = setup_flow(db, -88 if case == "fee" else 88,
                   {"fee": "platform_fee", "refund": "refund_in", "internal": "internal_transfer"}.get(case),
                   related_order_no="T200P"+ref)
    if case == "other":
        f.platform_order_no = "9876543210123456789"
    if case == "foreign_owner":
        setup_order(db,"9876543210123456789").alipay_flow_no = f.transaction_no
    if case == "ambiguous":
        other = setup_order(db,"9876543210123456789")
        setup_flow(db, 88, related_order_no="T200P"+other.order_no)
    db.flush()
    if case not in ("ambiguous", "foreign_owner"):
        assert not _has_order_payment_evidence(db, o)
    assert reverse.backfill(db).filled_flow_no == 0
    assert not o.alipay_flow_no


@pytest.mark.parametrize("desc", ["退回支付手续费", "消费券代付扣回", "软件服务费", "店铺过户", "交易退款"])
def test_settlement_credit_is_not_always_payment(db_session, desc):
    from app.models.settlement import OrderSettlement
    db = db_session
    o = setup_order(db)
    db.add(OrderSettlement(order_no=o.order_no, pay_no="X", entry_type="收入", description=desc, income=88))
    db.flush()
    assert not amounts.covered_orders(db, o.order_no) and not amounts.covered_orders(db)


@pytest.mark.parametrize("description,positive", [("货款收款", True), ("货款收款退款", False), ("消费券返还", False)])
def test_other_entry_requires_explicit_sale(db_session, description, positive):
    from app.models.settlement import OrderSettlement
    db = db_session
    o = setup_order(db)
    db.add(OrderSettlement(order_no=o.order_no, pay_no="X", entry_type="其它", description=description, income=88))
    db.flush()
    assert (o.order_no in amounts.covered_orders(db)) is positive



@pytest.mark.parametrize("scenario", ["early", "reference", "split", "merge", "remark", "released", "settled"])
def test_no_backdated_or_already_covered_receipt(db_session, scenario):
    db = db_session
    o = setup_order(db)
    o.order_date = date(2026, 6, 2)
    early = scenario in ("early", "reference", "split", "merge")
    if scenario == "merge":
        other = setup_order(db, "9876543210123456789")
        other.paid_amount = Decimal("12")
    if scenario == "split":
        setup_flow(db, 40, txn="B", day=2)
    if scenario == "settled":
        from app.models.settlement import OrderSettlement
        db.add(OrderSettlement(order_no=o.order_no, pay_no="W", entry_type="交易收款", income=88))
    if scenario == "released":
        o.shop_received_amount = Decimal("88")
    f = setup_flow(db, {"split": 48, "merge": 100}.get(scenario, 88),
                   day=1 if early else 2, memo="订单 9876543210123456789" if scenario == "remark" else None,
                   related_order_no=o.order_no if scenario == "reference" else None)
    assert amounts.analyze(db).matched == amounts.match(db).linked_flow_no == 0
    assert reverse.backfill(db).filled_flow_no == 0
    assert not o.alipay_flow_no and f.reconciliation_status != "matched"


@pytest.mark.parametrize("age,confirmed,expected_wait", [(90, 0, True), (90, 2, True), (90, 3, False),
                                                        (9, 4, False), (9, None, True), (90, None, False)])
def test_monthly_reconciliation_follows_customer_confirmation(db_session, age, confirmed, expected_wait):
    o = setup_order(db_session)
    o.order_date = date.today() - timedelta(days=age)
    o.customer_confirmed_date = None if confirmed is None else date.today() - timedelta(days=confirmed)
    db_session.flush()
    result = recon.run_revenue_alipay(db_session, record_exceptions=False)
    keys = {row.key: row.expected for row in result.diffs}
    month = o.order_date.strftime("%Y-%m") + " 兜底"
    assert keys.get("结算窗口内待放款") == (88 if expected_wait else None)
    assert keys.get(month) == (None if expected_wait else 88)
