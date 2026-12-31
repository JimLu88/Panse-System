from datetime import date, datetime
from decimal import Decimal

import pytest

from app.models.order import Order
from app.models.settlement import OrderSettlement
from app.services.legacy_order_evidence import report_refunds
from app.services.order_financials import report_terms
from app.services.reconciliation_service import run_revenue_alipay
from app.services.unified_finance_settlement_evidence import aggregate_partial_refunds

OID = "5200000000000000123"


def sample():
    o = dict(order_no=OID, platform="淘宝", status="signed", order_date=date(2026, 9, 14),
             is_refill=False, paid_amount=1345, refund_amount=0)
    receipt = dict(id=11, source="wechat", order_no=OID, pay_no="2026000000000000001",
                   entry_type="交易收款", remark="订单{" + OID + "}打款", income=1345, expense=0,
                   settle_time=datetime(2026, 10, 14, 12, 37))
    refund = dict(receipt, id=12, pay_no="2026000000000000002", entry_type="交易退款(售后)",
                  income=0, expense=189, remark="订单{" + OID + "}退款",
                  settle_time=datetime(2026, 11, 4, 8, 5))
    return dict(orders=[o], order_settlements=[receipt, refund])


def test_historical_aggregate_refund(db_session):
    t = sample()
    o = Order(**t["orders"][0])
    db_session.add_all([o] + [OrderSettlement(**v) for v in t["order_settlements"]])
    db_session.flush()
    assert OID not in report_refunds(db_session, today=date(2026, 11, 3))
    proof = report_refunds(db_session, today=date(2026, 11, 4))
    assert report_terms(o, proof, Decimal(0)) == (Decimal(189), 0)
    assert o.refund_amount == 0
    result = run_revenue_alipay(db_session, record_exceptions=False)
    assert OID in result.verified_keys
    o.refund_amount = Decimal(189)
    db_session.flush()
    assert OID not in report_refunds(db_session)
    assert report_terms(o, proof, Decimal(0)) == (Decimal(189), 0)


def test_coupon_credit_is_not_a_customer_refund():
    t = sample()
    t["order_settlements"].append(dict(t["order_settlements"][0], id=13, pay_no="2026000000000000003",
                                     entry_type="扣款退回", income="1.73", remark="消费券退款"))
    assert aggregate_partial_refunds(t, "2026-11-04")[OID] == dict(
        amount_cents=18900, date="2026-11-04", settlement_ids=[11, 12])


@pytest.mark.parametrize("case", [
    "refund_amount", "compensation_total", "shop_received_amount", "is_refill", "cancelled", "wrong_pay",
    "wrong_order", "future", "before", "before_order", "full", "negative", "duplicate", "extra_receipt",
    "no_ref", "mixed", "fee_only", "mixed_after", "refund_in", "child", "flow", "partial_in_order",
])
def test_aggregate_declines_ambiguous_evidence(case):
    t = sample()
    o = t["orders"][0]
    a, b = t["order_settlements"]
    if case in o or case in ("compensation_total", "shop_received_amount"):
        o[case] = 1
    elif case == "cancelled":
        o["status"] = "cancelled"
    elif case == "wrong_pay":
        a["income"] = 1344
    elif case == "wrong_order":
        b["order_no"] = "123"
    elif case == "future":
        b["settle_time"] = "2026-11-04T16:00:00+00:00"
    elif case == "before":
        b["settle_time"] = "2026-10-14T12:36:59"
    elif case == "before_order":
        o["order_date"] = date(2026, 10, 15)
    elif case == "full":
        b["expense"] = 1345
    elif case == "negative":
        b["expense"] = -189
    elif case == "duplicate":
        b["pay_no"] = a["pay_no"]
    elif case == "extra_receipt":
        t["order_settlements"].append(dict(a, pay_no="2026000000000000003"))
    elif case == "no_ref":
        b["remark"] = ""
    elif case == "mixed":
        a["source"] = "alipay"
    elif case == "fee_only":
        b["entry_type"] = "扣款退回"
    elif case == "mixed_after":
        t["after_sales"] = [dict(platform_order_no="123,T200P" + OID)]
    elif case == "refund_in":
        t["alipay_flows"] = [dict(related_order_no=OID, reconciliation_type="refund_in")]
    elif case == "child":
        t["order_details"] = [dict(order_no=OID, refund_amount=189)]
    elif case == "flow":
        t["alipay_flows"] = [dict(remark="保证金退款-T200P" + OID)]
    elif case == "partial_in_order":
        o["refund_amount"] = 189
    else:
        pytest.fail(case)
    assert not aggregate_partial_refunds(t, "2026-11-04")


def net_sample():
    t = sample()
    t["orders"][0].update(buyer_freight=60, buyer_payable_amount=2765.31, paid_amount=2816.69,
                          refund_amount=8.62, customer_confirmed_date=date(2026, 10, 14))
    t["order_settlements"].pop()
    t["order_settlements"][0]["income"] = 2816.69
    t["order_details"] = [dict(source="import", order_no=OID, sub_order_no=OID, amount="2765.31",
                               refund_amount="8.62", line_status="signed")]
    return t


def test_net_payment_no_second_refund(db_session):
    from app.models.order import OrderDetail
    t = net_sample()
    o = Order(**t["orders"][0])
    db_session.add_all([o, OrderSettlement(**t["order_settlements"][0]), OrderDetail(**t["order_details"][0])])
    db_session.flush()
    db_session.refresh(o)
    refunds = report_refunds(db_session)
    assert report_terms(o, refunds, Decimal(0)) == (0, 0)
    assert o.refund_amount == Decimal("8.62")
    assert OID in run_revenue_alipay(db_session, record_exceptions=False).verified_keys
    o.refund_amount = Decimal("9")
    assert report_terms(o, refunds, Decimal(0)) == (9, 0)


@pytest.mark.parametrize("field", ["buyer_freight", "buyer_payable_amount", "paid_amount", "refund_amount",
                                   "customer_confirmed_date", "child", "refund", "extra", "absent", "payment"])
def test_no_net_without_explicit_evidence(field):
    t = net_sample()
    if field == "child":
        t["order_details"][0]["refund_amount"] = 0
    elif field == "refund":
        t["order_settlements"].append(sample()["order_settlements"][1])
    elif field == "extra":
        t["order_details"] *= 2
    elif field == "absent":
        t["order_details"] = []
    elif field == "payment":
        t["order_settlements"][0]["income"] = "2825.31"
    else:
        t["orders"][0][field] = None
    assert not aggregate_partial_refunds(t, "2026-10-14")
