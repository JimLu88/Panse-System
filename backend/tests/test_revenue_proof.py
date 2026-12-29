"""Audit the two sides independently. No update to any sale or expense."""
from dataclasses import asdict
from datetime import date, datetime
from decimal import Decimal as D

import pytest

from app.models.exception import DataException
from app.models.finance import AlipayFlow
from app.models.order import Order, OrderDetail
from app.models.settlement import OrderSettlement
from app.services import exception_recheck_service as checks, reconciliation_service as rs

NO = "5200000000000000001"
SUB = "5200000000000000002"


def sale(db, refund=100, paid=100):
    db.add(Order(platform="淘宝", order_no=NO, paid_amount=D(paid), refund_amount=D(refund),
                 qty=1, order_date=date(2026, 4, 10), status="signed", is_refill=False))


def flow(db, amount, kind="交易付款", *, ref="T200P" + NO, tx="tx", cat="customer_payment",
         account="企业号", note="", platform=None):
    db.add(AlipayFlow(account=account, transaction_no=tx, transaction_type=kind,
                      transaction_time=datetime(2026, 5, 30, 21), amount=D(amount),
                      reconciliation_type=cat, related_order_no=ref, remark=note,
                      platform_order_no=platform))


def check(db):
    db.flush()
    r = rs.run_revenue_alipay(db, period_start=date(2026, 4, 1),
                              period_end=date(2026, 4, 30), record_exceptions=False)
    assert "verified_keys" not in asdict(r)
    return rs.verified_reconciliation_key(r, NO)


def test_refund_and_coupon_mirror_in_later_month(db_session):
    sale(db_session, 70)
    flow(db_session, 100)
    flow(db_session, -50, "交易退款", cat="refund", ref=NO + "_789")
    flow(db_session, -20, "交易退款", cat="refund", ref=NO + "_790")
    flow(db_session, 30, "交易分账", note="消费券代付资金扣回")
    assert check(db_session)


@pytest.mark.parametrize("ref,tx,expect", [(NO, "tx", True), (SUB, "tx", False), (NO, "other", False)])
def test_child_requires_ownership_original_trade_and_note(db_session, ref, tx, expect):
    sale(db_session)
    db_session.add(OrderDetail(order_no=NO, sub_order_no=SUB, source="import", amount=D(100)))
    flow(db_session, 100)
    flow(db_session, -100, "交易退款", cat="refund", ref=SUB + "_912345", tx=tx,
         note=f"售后退款-{tx}-T200P{ref}")
    assert check(db_session) is expect


@pytest.mark.parametrize("mode", ["missing", "conflicting", "duplicate", "different_gross", "different_trade"])
def test_no_false_discharge(db_session, mode):
    sale(db_session)
    flow(db_session, 98 if mode == "different_gross" else 100)
    if mode != "missing":
        flow(db_session, -98 if mode == "different_gross" else -100,
             "交易退款", cat="refund", tx="y" if mode == "different_trade" else "tx",
             platform=SUB if mode == "conflicting" else None)
    if mode == "duplicate":
        flow(db_session, -100, "交易退款", cat="refund")
    assert not check(db_session)


def test_margin_debit_is_not_a_second_refund(db_session):
    sale(db_session)
    flow(db_session, 100, cat="refund_in")
    flow(db_session, -100, "其它", cat="refund", note="保证金退款-tx-T200P" + NO)
    flow(db_session, 15, "交易分账", cat="platform_fee")
    assert check(db_session)


def test_aggregate_receipt_and_refund_only_once(db_session):
    sale(db_session)
    for typ, inc, exp in [("交易收款", 100, 0), ("交易退款(售后)", 0, 100), ("扣款", 0, 10)]:
        db_session.add(OrderSettlement(order_no=NO, pay_no=typ, source="agent", entry_type=typ,
                                       income=D(inc), expense=D(exp)))
    assert check(db_session)
    flow(db_session, 100)
    assert not check(db_session)


def test_yulibao_not_customer_money(db_session):
    sale(db_session, 0)
    flow(db_session, 100)
    flow(db_session, 280000, "其它", cat="internal_transfer", ref=SUB, note="余利宝赎回")
    db_session.flush()
    result = rs.run_revenue_alipay(db_session, record_exceptions=False)
    assert not any("兜底" in d.key for d in result.diffs)


def test_unknown_or_missing_data_cannot_autoclose(db_session, monkeypatch):
    db = db_session
    rs._record_exception(db, rule="ledger_check", key="A", diff_amount=D(1), message="test")
    db.flush()
    alert = db.query(DataException).filter_by(source_pk="ledger_check:A").one()
    for severity, key in [("not_available", "A"), ("ok", "B"), ("ok", "A")]:
        item = rs.ReconciliationDiff(key, D(0), D(1), D(1), severity, "not reconciled")
        r = rs._result("ledger_check", None, None, [item])
        assert not rs._autoclose_resolved_diffs(db, {"ledger_check": r})
        assert alert.status == "open"
    monkeypatch.setitem(rs.RULES, "ledger_check", lambda *a, **kw: 1 / 0)
    assert checks.recheck(db, alert)
    assert not checks.bulk_close_resolved(db, types=["reconciliation_diff"])
    assert alert.status == "open"


def test_aggregate_missing_reference_not_gross_proof(db_session):
    sale(db_session, 0)
    db_session.add(OrderSettlement(order_no=NO, pay_no="", source="agent",
                                   entry_type="交易收款", income=D(100), expense=D(0)))
    assert not check(db_session)


def test_mislabelled_transfer_not_order_income(db_session):
    sale(db_session, 0)
    flow(db_session, 100, cat="internal_transfer")
    assert not check(db_session)


@pytest.mark.parametrize("case", ["standalone", "mirror", "unequal", "wrong", "twice"])
def test_transferred_shop_refund_claims_whole_reference_once(db_session, case):
    sale(db_session, 40)
    txn = "2026010100000000000000000001"
    ref = NO + "_123456789012345678"
    flow(db_session, 100, "收入", tx=txn, platform=NO, account="个体户私账")
    if case != "standalone":
        flow(db_session, 97, "交易分账", tx=txn, platform=NO, note="店铺过户" + NO)
        flow(db_session, -40, "交易退款", tx=txn, ref=ref, cat="refund", platform=NO)
    for _ in range(2 if case == "twice" else 1):
        flow(db_session, -39 if case == "unequal" else -40, "退款", account="个体户私账",
             tx=txn + "*" + (SUB if case == "wrong" else ref), ref=ref, cat="refund", platform=NO)
    assert check(db_session) == (case in {"standalone", "mirror"})
