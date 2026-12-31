from copy import deepcopy
from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import patch

import pytest
from sqlalchemy import text
from app.models.order import Order, OrderDetail
from app.models.finance import AlipayFlow
from app.models.settlement import OrderSettlement
from app.models.exception import DataException
from app.services import alert_service, system_monitor, post_import_ai_service as ai
from app.services.data_quality_service import distinct_enterprise_postings
from app.services.legacy_order_evidence import report_refunds
from app.services.settlement_import_service import route_alipay_flows
from app.services.unified_finance_settlement_evidence import confirmed_child_returns


def test_one_notification_per_change_and_priority(db_session):
    db = db_session
    def add(key, severity="warn", body="same", kind="missing_tracking"):
        return alert_service.upsert(db, kind=kind, severity=severity, title=key, body=body,
                                    dedupe_key=key, auto_resolve_after_minutes=15, push_notify=False)
    with patch("app.services.sse_bus.publish") as push:
        a = add("a")
        for _ in range(50):
            assert add("a").id == a.id
        assert push.call_count == 1
        add("a", body="changed")
        assert push.call_count == 2
        add("a", "critical")
        add("b", kind="refund_pending")
        for i in range(110):
            add(str(i))
        assert [r.title for r in alert_service.list_active(db, limit=2)] == ["a", "b"]


def test_revision_is_not_filename_prefix(db_session):
    from pathlib import Path
    from alembic.script import ScriptDirectory
    heads = ScriptDirectory(str(Path(__file__).resolve().parents[1] / "alembic")).get_heads()
    db_session.execute(text("CREATE TABLE alembic_version (version_num TEXT)"))
    for value in heads:
        db_session.execute(text("INSERT INTO alembic_version VALUES (:v)"), {"v": value})
    assert system_monitor._check_migrations(db_session).status == "ok"
    db_session.execute(text("UPDATE alembic_version SET version_num='0166'"))
    assert system_monitor._check_migrations(db_session).status == "fail"


def test_one_qty_ticket(db_session):
    a = Order(platform="淘宝", order_no="aa", qty=0, status="cancelled", paid_amount=0)
    b = Order(platform="淘宝", order_no="bb", qty=0, status="paid", paid_amount=455)
    db_session.add_all([a, b])
    db_session.flush()
    assert ai.quantity_issue(db_session, a) is None
    assert ai.quantity_issue(db_session, b)
    data = {"order_qty_invalid": [{"order_no": "bb", "qty": 0}]}
    assert ai._write_deterministic(db_session, data) == 1
    assert ai._write_deterministic(db_session, data) == 0
    assert db_session.query(DataException).count() == 1


OID = "1234567890123456789"
DAY = "2026-12-05"
TIME = datetime.fromisoformat(DAY+"T10:00:00")
def make():
    paid = dict(id=1, account="企业号", transaction_no="tx", transaction_type="交易付款",
                transaction_time=TIME, related_order_no="T200P"+OID, reconciliation_type="customer_payment",
                amount=Decimal("81.64"), balance=100)
    lines = [dict(order_no=OID, sub_order_no="9"+str(i), amount=Decimal("20.41"), source="import") for i in range(4)]
    flows = [paid] + [dict(paid, id=i+2, transaction_type="交易退款", transaction_time=TIME.replace(hour=11, second=i),
             related_order_no=line["sub_order_no"]+"_123", reconciliation_type="refund",
             amount=Decimal("-20.41"), balance=Decimal("100")-Decimal("20.41")*(i+1),
             remark="售后退款-tx-T200P"+OID) for i,line in enumerate(lines)]
    return dict(orders=[dict(order_no=OID, platform="淘宝", status="signed", paid_amount=Decimal("81.64"), refund_amount=0)],
                alipay_flows=flows, order_details=lines,
                order_settlements=[dict(order_no=OID, source="alipay", settle_time=TIME, pay_no="ali:123",
                                        entry_type="交易付款", income=Decimal("81.64"), expense=0)])


def test_real_legacy_and_shadow_agree(db_session):
    t = make()
    assert confirmed_child_returns(t, DAY)[OID]["amount_cents"] == 8164
    for table, model in (("orders",Order), ("order_details",OrderDetail),
                         ("alipay_flows", AlipayFlow), ("order_settlements", OrderSettlement)):
        db_session.add_all([model(**x) for x in t[table]])
    db_session.flush()
    assert report_refunds(db_session, today=TIME.date())[OID] == (Decimal("81.64"), Decimal(0))
    assert db_session.query(Order).one().refund_amount == 0
    assert not confirmed_child_returns(t, "2026-12-04")
    assert route_alipay_flows(db_session, only_flow_ids={2,3,4,5})["inserted"] == 0
    assert db_session.query(OrderSettlement).count() == 1


def margin_split():
    t = make()
    o = t["orders"][0]
    o.update(order_date=TIME.date(), ship_date=TIME.date(), qty=1, product_name="木块小样",
             paid_amount=Decimal("63.03"), refund_amount=Decimal("42.02"))
    t["order_details"] = t["order_details"][:2]
    t["order_settlements"][0]["income"] = o["paid_amount"]
    t["alipay_flows"] = t["alipay_flows"][:3]
    t["alipay_flows"][0]["amount"] = o["paid_amount"]
    note = "保证金退款-tx-T200P"+OID
    for debit, line, value in zip(t["alipay_flows"][1:], t["order_details"], ("42.02", "21.01")):
        line.update(amount=Decimal(value), line_status="signed")
        debit.update(transaction_type="其它", related_order_no="T200P"+OID, platform_order_no=OID,
                     remark=note, amount=-Decimal(value), balance=Decimal("100"))
    t["after_sales"] = [dict(id=1, status="auto", alipay_flow_no="tx", platform_order_no=OID,
                             reason=note, out_platform_total=Decimal("42.02"), direct_compensation=Decimal(0))]
    return t


def test_margin_split_legacy_and_shadow(db_session):
    from app.models.marketing import AfterSales
    from app.services.order_financials import report_terms
    from app.services.unified_finance_source import build_snapshot, _jsonable
    from app.services.unified_finance_engine import calculate
    t = margin_split()
    for table, model in (("orders", Order), ("order_details", OrderDetail), ("after_sales", AfterSales),
                         ("alipay_flows", AlipayFlow), ("order_settlements", OrderSettlement)):
        db_session.add_all([model(**x) for x in t[table]])
    db_session.flush()
    original = db_session.query(Order).one()
    proof = report_refunds(db_session, today=TIME.date())
    assert report_terms(original, proof, Decimal(7)) == (Decimal("63.03"), Decimal(7))
    assert original.refund_amount == Decimal("42.02")
    source = dict(tables=_jsonable(t), settings=[])
    for stored in ("42.02", "63.03"):
        source["tables"]["orders"][0]["refund_amount"] = stored
        snap = build_snapshot(source=source, as_of=DAY)
        assert sum(r["amount_cents"] for r in snap["normalized"]["refunds"]) == 6303
        data = calculate(snap)["datasets"]
        assert data["orders"][0]["revenue_cents"] == 0
        assert any(r["category"] == "wood" and r["cost_cents"] > 0 for r in data["components"])
        debits = [r for r in data["cash_treatment"] if r["id"] in ("alipay:2", "alipay:3")]
        assert len(debits) == 2 and sum(r["settled_cents"] for r in debits) == 6303
        assert not any(r["excess_cents"] or r["pending_cents"] for r in debits)
    source["tables"]["orders"][0]["refund_amount"] = "42.02"
    source["settings"] = [dict(key="fin_margin_refund_reclassify_on", value_plain="0")]
    assert sum(r["amount_cents"] for r in build_snapshot(source=source, as_of=DAY)["normalized"]["refunds"]) == 4202


@pytest.mark.parametrize("case", ["duplicate", "mixed", "other", "after", "mirror", "cash", "child", "date",
                                 "future", "statement", "no_shipping", "same_time", "partial", "paired"])
def test_split_margin_uncertain_stays_open(case):
    from app.services.unified_finance_settlement_evidence import split_margin_proof
    t = margin_split()
    o, flows = t["orders"][0], t["alipay_flows"]
    day = DAY
    if case == "duplicate": flows.append(deepcopy(flows[-1]))
    if case == "mixed": flows[-1]["transaction_no"] = "unknown"
    if case == "other": flows.append(dict(flows[-1], id=11, transaction_type="交易退款"))
    if case == "after": t["after_sales"][0]["direct_compensation"] = Decimal(1)
    if case == "mirror": t["after_sales"] = []
    if case == "cash": flows[0]["amount"] = Decimal(64)
    if case == "child": t["order_details"][0]["amount"] = Decimal(42)
    if case == "date": o["refund_date"] = "2026-12-04"
    if case == "future": day = "2026-12-04"
    if case == "statement": t["order_settlements"].append(dict(t["order_settlements"][0]))
    if case == "no_shipping": o["ship_date"] = None
    if case == "same_time": flows[-1]["transaction_time"] = flows[1]["transaction_time"]
    if case == "partial": o["refund_amount"] = Decimal(3)
    if case == "paired": t["after_sales_payment_links"] = [{"alipay_flow_id": 3}]
    assert split_margin_proof(t, o, flows[1:], day) is None


@pytest.mark.parametrize("case", ["balance", "stamp", "child", "parent", "paid", "earlier", "after",
                                  "missing", "partial", "duplicate", "other", "manual", "mirror"])
def test_fail_closed(case):
    t=make()
    a,b=t["alipay_flows"][-2:]
    if case=="balance": a["balance"]=b["balance"]
    if case=="stamp": a["transaction_time"]=b["transaction_time"]
    if case=="child": a["related_order_no"]=b["related_order_no"]
    if case=="parent": a["remark"]+=" T200P999999999999999999"
    if case=="paid": t["orders"][0]["paid_amount"]=80
    if case=="earlier": a["transaction_time"]=TIME.replace(hour=9)
    if case=="after": t["after_sales"]=[{"platform_order_no": OID}]
    if case=="missing": t["alipay_flows"].pop()
    if case=="partial": t["orders"][0]["refund_amount"]=5
    if case=="duplicate": t["alipay_flows"].append(deepcopy(a))
    if case=="other": a["account"]="主力号"
    if case=="manual": t["order_details"][1]["source"]="manual"
    if case=="mirror": t["order_settlements"].append({"entry_type":"交易退款","order_no":OID})
    assert not confirmed_child_returns(t,DAY)


def test_real_postings_are_not_duplicates():
    f=[AlipayFlow(**r) for r in make()["alipay_flows"][1:]]
    assert distinct_enterprise_postings(f)
    f[0].balance=None
    assert not distinct_enterprise_postings(f)
