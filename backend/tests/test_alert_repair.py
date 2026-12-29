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
