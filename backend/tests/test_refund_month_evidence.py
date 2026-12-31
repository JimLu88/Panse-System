from datetime import date, datetime
from decimal import Decimal

import pytest

from app.models.order import Order
from app.models.finance import AlipayFlow
from app.models.marketing import AfterSales
from app.services import reconciliation_service as r

NO = "5100000000000000002"
TX = "2026010190000000000000000000"
DAY = date(2026, 6, 30)


def fixture(db, kind="售后退款", cat="refund", amount=80, dated=True):
    o = Order(order_no=NO, platform="淘宝", status="signed", order_date=date(2026, 5, 2),
              paid_amount=100, refund_amount=amount, refund_date=DAY if dated else None)
    p = AlipayFlow(account="企业号", amount=100, transaction_time=datetime(2026, 5, 20),
                   transaction_no=TX, transaction_type="交易付款", reconciliation_type="customer_payment",
                   related_order_no="T200P"+NO, platform_order_no=NO)
    f = AlipayFlow(account="企业号", amount=-80, transaction_time=datetime(2026, 6, 30, 18),
                   transaction_no=TX, transaction_type="交易退款" if kind == "售后退款" else "其它",
                   reconciliation_type=cat, platform_order_no=NO, remark=f"{kind}-{TX}-T200P{NO}",
                   related_order_no=NO+"_123" if kind == "售后退款" else "T200P"+NO)
    db.add_all([o, p, f])
    return o, p, f


def run(db, first=DAY, end=DAY):
    db.flush()
    return r.run_refund_reconciliation(db, period_start=first, period_end=end, record_exceptions=False)


@pytest.mark.parametrize("kind,cat", [("售后退款", "refund"), ("售后支付", "aftersales"),
                                      ("保证金退款", "refund"), ("保证金退款", "refund_out")])
def test_exact_original_not_category(db_session, kind, cat):
    o, p, f = fixture(db_session, kind, cat)
    result = run(db_session)
    assert r.verified_reconciliation_key(result, "2026-06")
    assert result.diffs[0].actual == 80
    assert not db_session.dirty and f.reconciliation_type == cat and o.refund_date == DAY


@pytest.mark.parametrize("case", ["wrong_order", "other_tx", "bad_ref", "duplicate", "mismatch", "positive",
                                   "bad_category", "different_day", "no_receipt", "receipt_later", "cancelled_tx"])
def test_refuse_ambiguous_debits(db_session, case):
    o, p, f = fixture(db_session)
    if case == "wrong_order":
        f.platform_order_no = "OTHER"
    elif case == "other_tx":
        p.transaction_no = TX+"1"
    elif case == "bad_ref":
        f.related_order_no = "other"
    elif case == "duplicate":
        db_session.add(AlipayFlow(account="企业号", amount=f.amount, transaction_time=f.transaction_time,
            transaction_type=f.transaction_type, transaction_no=TX, reconciliation_type="refund",
            platform_order_no=NO, related_order_no=f.related_order_no, remark=f.remark))
    elif case == "mismatch":
        f.amount = -79
    elif case == "positive":
        f.amount = 80
        f.reconciliation_type = "refund_out"
    elif case == "bad_category":
        f.reconciliation_type = "internal_transfer"
    elif case == "different_day":
        o.refund_date = date(2026, 6, 29)
    elif case == "no_receipt":
        db_session.expunge(p)
    elif case == "receipt_later":
        p.transaction_time = datetime(2026, 7, 1)
    else:
        f.remark += "撤销"
    assert not r.verified_reconciliation_key(run(db_session, date(2026, 6, 1)), "2026-06")


def test_same_amount_wrong_order_not_certified(db_session):
    o, p, f = fixture(db_session, "保证金退款", "refund_out")
    f.platform_order_no = "unrelated"
    result = run(db_session)
    assert result.diffs[0].diff == 0
    assert not r.verified_reconciliation_key(result, "2026-06")


def test_undated_debit_needs_order_or_independent_support(db_session):
    o, p, f = fixture(db_session, "保证金退款", "refund_out", 0, False)
    p.amount = o.paid_amount = 80
    p.reconciliation_type = "refund_in"
    assert not r.verified_reconciliation_key(run(db_session), "2026-06")
    db_session.add(AfterSales(platform_order_no=NO, alipay_flow_no=TX, direct_compensation=80))
    result = run(db_session, None, None)
    assert r.verified_reconciliation_key(result, "2026-06")
    assert len(result.diffs) == 1 and o.refund_amount == 0 and o.refund_date is None
    p.reconciliation_type = "customer_payment"
    assert not r.verified_reconciliation_key(run(db_session), "2026-06")


def test_split_guarantee_cross_month(db_session):
    o, p, f = fixture(db_session, "保证金退款", "refund_out", 100, False)
    p.amount = 80
    p.reconciliation_type = "refund_in"
    db_session.add(AlipayFlow(account="企业号", amount=20, transaction_time=p.transaction_time,
        transaction_type="交易付款", transaction_no=TX, reconciliation_type="refund_in",
        platform_order_no=NO, related_order_no=p.related_order_no))
    db_session.add(AlipayFlow(account="企业号", amount=-20, transaction_time=datetime(2026, 7, 1),
        transaction_type="其它", transaction_no=TX, reconciliation_type="refund_out",
        platform_order_no=NO, related_order_no=f.related_order_no, remark=f.remark))
    result = run(db_session, None, None)
    assert [(t.key, t.actual, t.diff) for t in result.diffs] == [("2026-06", 80, 0), ("2026-07", 20, 0)]
    assert run(db_session).diffs[0].expected == 80


def test_old_private_receipt(db_session):
    o, p, f = fixture(db_session, "保证金退款", "refund", 80)
    p.account = "个体户私账"
    p.transaction_type = "收入"
    p.amount = o.paid_amount = 80
    p.reconciliation_type = "refund_in"
    assert r.verified_reconciliation_key(run(db_session), "2026-06")
    p.transaction_no = TX+"1"
    assert not r.verified_reconciliation_key(run(db_session), "2026-06")
