from datetime import date, datetime
from decimal import Decimal as D

import pytest

from app.models.aftersales_payment import AfterSalesPaymentLink as Link
from app.models.exception import DataException
from app.models.finance import AlipayFlow as Flow, WanshifuOrder
from app.models.marketing import AfterSales as Case
from app.models.order import Order
from app.models.prepay_ledger import PrepayLedger
from app.services.reconciliation_service import (
    run_aftersales_payout, verified_reconciliation_key, _autoclose_resolved_diffs,
)


DAY = date(2026, 9, 1)
PAID = datetime(2026, 8, 31, 1, 2)


def linked(db):
    o = Order(order_no="A", platform="淘宝", status="signed")
    a = Case(platform_order_no="A", alipay_flow_no="TX", processed_at=DAY, status="auto_linked",
             good_review_refund=100, payment_link_managed=True, out_platform_total=100)
    f = Flow(account="主力号", transaction_no="TX", amount=-100, transaction_time=PAID,
             reconciliation_type="aftersales", reconciliation_status="matched")
    db.add_all([o, a, f])
    db.flush()
    l = Link(alipay_flow_id=f.id, order_id=o.id, after_sales_id=a.id, category="price_difference",
             status="confirmed", allocated_amount=100)
    db.add(l)
    db.flush()
    return a, f, l


def result(db, **kwargs):
    db.flush()
    return run_aftersales_payout(db, record_exceptions=False, **kwargs)


def test_full_month_cross_month_duplicate_and_revocation(db_session):
    db = db_session
    a, f, link = linked(db)
    db.add(PrepayLedger(category="aftersales", pay_no="TX", pay_date=PAID.date(), amount=100, order_no="A"))
    r = result(db)
    assert r.total_diffs == 1 and verified_reconciliation_key(r, "2026-09")
    assert r.diffs[0].actual == 100
    assert result(db, period_end=PAID.date()).diffs[0].severity == "not_available"
    assert result(db, period_start=DAY).diffs[0].actual == 100
    link.status = "voided"
    db.flush()
    r = run_aftersales_payout(db)
    assert not verified_reconciliation_key(r, "2026-09")
    assert _autoclose_resolved_diffs(db, {"aftersales_payout": r}) == 0
    link.status = "confirmed"
    r = result(db)
    assert _autoclose_resolved_diffs(db, {"aftersales_payout": r}) == 1
    assert db.query(DataException).filter_by(source_pk="aftersales_payout:2026-09").one().status == "resolved"


@pytest.mark.parametrize("which,value", [
    ("l.status", "proposed"), ("l.status", "rejected"), ("l.status", "voided"),
    ("l.accounting_target", "order_install"), ("l.order_id", None), ("l.after_sales_id", None),
    ("l.category", "repair_service"), ("l.allocated_amount", 99), ("l.allocation_key", "split"),
    ("a.alipay_flow_no", "different"), ("a.status", "link_voided"), ("a.good_review_refund", 101),
    ("f.amount", 100), ("f.amount", -99), ("f.platform_order_no", "B"),
    ("f.transaction_time", None), ("f.reconciliation_status", "open"), ("f.reconciliation_type", "refund"),
])
def test_changed_evidence_does_not_clear(db_session, which, value):
    a, f, link = linked(db_session)
    setattr(dict(a=a, f=f, l=link)[which[0]], which[2:], value)
    assert not verified_reconciliation_key(result(db_session), "2026-09")


@pytest.mark.parametrize("kind", ["other_order", "split", "refund", "ledger"])
def test_ambiguous(db_session, kind):
    db = db_session
    a, f, l = linked(db)
    if kind == "other_order":
        db.add(Case(platform_order_no="B", alipay_flow_no="TX", processed_at=PAID.date()))
    elif kind == "split":
        db.add(Link(alipay_flow_id=f.id, allocation_key="two", category="repair_service",
                    allocated_amount=1, status="confirmed"))
    elif kind == "refund":
        db.add(Flow(account="主力号", transaction_no="TX_1", amount=100))
    else:
        db.add(PrepayLedger(category="aftersales", pay_no="TX", pay_date=PAID.date(), amount=99))
    assert not verified_reconciliation_key(result(db, period_start=DAY), "2026-09")


def test_direct_compensation_must_have_managed_payment(db_session):
    a, f, l = linked(db_session)
    a.good_review_refund, a.direct_compensation, l.category = None, 100, "customer_compensation"
    db_session.add(Case(platform_order_no="other", processed_at=DAY, direct_compensation=90, status="auto"))
    r = result(db_session)
    assert verified_reconciliation_key(r, "2026-09") and r.diffs[0].actual == 100


def test_refund_keep_platform_fee_and_demand_separate_compensation(db_session):
    o = Order(order_no="A", platform="淘宝", status="cancelled", refund_date=DAY, paid_amount=85,
              refund_amount=85, compensation_total=0)
    a = Case(platform_order_no="A", alipay_flow_no="TX", processed_at=DAY, status="已完成",
             compensation_fee=85, direct_compensation=0)
    db_session.add_all([o, a])
    for t, k, value in [("交易付款", "customer_payment", 85), ("交易分账", "platform_fee", -1),
                        ("交易退款", "refund", -85)]:
        db_session.add(Flow(account="企业号", platform_order_no="A", transaction_no="TX",
                            transaction_time=datetime(2026, 9, 1), amount=value, transaction_type=t, reconciliation_type=k))
    r = result(db_session)
    assert verified_reconciliation_key(r, "2026-09") and r.diffs[0].expected == 0
    a.direct_compensation = None
    assert not verified_reconciliation_key(result(db_session), "2026-09")
    a.direct_compensation = 0
    o.refund_amount = 84
    assert not verified_reconciliation_key(result(db_session), "2026-09")


def test_prepay_no_monthly_guess(db_session):
    db = db_session
    db.add(Order(order_no="A", platform="淘宝"))
    db.add(Case(platform_order_no="A", processed_at=DAY, second_visit_fee=82, alipay_flow_no="X", status="已完成"))
    p = PrepayLedger(category="aftersales", amount=82, pay_no="X", order_no="A", pay_date=DAY)
    db.add(p)
    assert verified_reconciliation_key(result(db), "2026-09")
    p.order_no = "B"
    r = result(db)
    assert r.diffs[0].diff == 0 and not verified_reconciliation_key(r, "2026-09")


@pytest.mark.parametrize("tag", ["logistics", "aftersales", "service_pending"])
def test_service_discount_requires_statement_and_payment(db_session, tag):
    db = db_session
    o = Order(order_no="A", platform="淘宝", status="signed", refund_amount=0, remark="维修 P123")
    a = Case(platform_order_no="A", processed_at=DAY, second_visit_fee=130, remark="维修 P123", status="已完成")
    f = Flow(account="主力号", transaction_no="T", amount=D("-129.99"), transaction_time=PAID,
             reconciliation_type=tag, counterparty="万师傅")
    w = WanshifuOrder(wsf_order_no="P123", matched_order_no="A", match_method="manual", status="交易成功",
                      service_type="家具|维修", net_amount=130, finished_time=datetime(2026, 9, 1))
    db.add_all([o, a, f, w])
    db.flush()
    assert result(db).diffs[0].actual == 0
    e = DataException(source_table="alipay_flows", exception_type="finance_flow_review",
                      source_pk=str(f.id), description="付款凭据", status="resolved")
    db.add(e)
    db.flush()
    p = dict(fid=f.id, eid=e.id, oid=o.id, wid=w.id, ticket="P123", paid=12999, gross=13000,
             sheet="b"*64, rownum=3)
    r = dict(flow=f.id, verified_flow_review=e.id, order=o.id, service_id=w.id, case_id=a.id,
             phone_line=4, paid=12999, gross=13000, discount=1, archive_sha="b"*64, statement_row_sha="c"*64,
             phone_sha="d"*64, row=3, tx="T", paid_at="2026-08-31T01:02:00+08:00")
    e.context = {"wsf_separate": {"proof": p, "receipt": r}}
    assert result(db).diffs[0].actual == D("129.99")
    assert verified_reconciliation_key(result(db), "2026-09")
    f.reconciliation_type = "install"
    assert not verified_reconciliation_key(result(db), "2026-09")
    f.reconciliation_type = tag
    e.context = {"wsf_separate": {"proof": p, "receipt": dict(r, discount=0)}}
    assert not verified_reconciliation_key(result(db), "2026-09")
    e.context = {"wsf_separate": {"proof": p, "receipt": r}}
    w.status = "交易关闭"
    assert not verified_reconciliation_key(result(db), "2026-09")


def test_cancelled_return_exact_payment_and_empty_suggestion(db_session):
    db = db_session
    a, f, l = linked(db)
    o = db.get(Order, l.order_id)
    o.status, f.platform_order_no = "cancelled", "A"
    a.payment_link_managed, a.status, a.second_inbound_confirmed = False, "已完成", "已确认"
    a.good_review_refund, a.return_pack_freight = None, 100
    l.status, l.category, l.after_sales_id, l.order_id = "proposed", "return_service", None, None
    assert verified_reconciliation_key(result(db), "2026-09")
    o.actual_freight = 100
    assert not verified_reconciliation_key(result(db), "2026-09")
    o.actual_freight = None
    l.status = "confirmed"
    assert not verified_reconciliation_key(result(db), "2026-09")
