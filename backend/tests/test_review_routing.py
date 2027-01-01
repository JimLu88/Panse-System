from decimal import Decimal

import pytest

from app.api.exceptions import open_count
from app.models.exception import DataException
from app.models.finance import AlipayFlow
from app.services.finance_review_service import flow_review, review_route


def route(value, amount="-10.00"):
    return review_route(flow_id=3, amount=amount, checked_at="2026-12-30",
                        review_index={"alipay:3": value} if value else {})


@pytest.mark.parametrize("reply,state", [(True, "answered"), (False, "listed")])
def test_sheet_snapshot_not_a_settlement(reply, state):
    assert route(("已扣杂费", 1000, reply))["state"] == state
    assert route(None)["state"] == "internal"


@pytest.mark.parametrize("value,amount", [
    (("已扣杂费", 999, True), "-10"), (("付款归属", 1000, False), "10"),
    (("付款归属", 1000, "False"), "-10"), (("其他", 1000, True), "-10"),
    (("已扣杂费", 1000, True), "-10.001"),
])
def test_reject_bad_evidence(value, amount):
    with pytest.raises(ValueError):
        route(value, amount)


def test_update_preserves_snapshot_without_reassigning_or_closing(db_session):
    db = db_session
    f = AlipayFlow(account="主力号", transaction_no="one", amount=Decimal("-10.00"))
    db.add(f)
    db.flush()
    r, created = flow_review(db, f, reason="原核对", evidence=["bill"], cost_status="已预留")
    assert created and r.context["owner"] == "财务复核"
    r.context = {**r.context, "review_route": {
        **review_route(flow_id=f.id, amount=f.amount, checked_at="2026-12-30",
                       review_index={f"alipay:{f.id}": ("付款归属", 1000, True)}),
        "preserve_reason": True}}
    db.flush()
    same, created = flow_review(db, f)
    assert not created and same.status == "open" and "原核对" in same.description
    assert same.context["cost_status"] == "已预留" and same.context["evidence"] == ["bill"]
    assert same.context["review_route"]["state"] == "answered"
    f.transaction_no = "two"
    same, _ = flow_review(db, f)
    assert same.context["review_route"]["state"] == "changed"
    assert same.context["review_route"]["previous"]["state"] == "answered"
    assert same.status == "open" and f.amount == Decimal("-10.00")


@pytest.mark.parametrize('merchant', ['123456789012345678', 'T200P123456789012345678', 'W-payment', None])
def test_flow_review_never_uses_merchant_as_sales_order(db_session, merchant):
    f = AlipayFlow(account="主力号", transaction_no="merchant-only", amount=Decimal("-10.00"),
                   related_order_no=merchant)
    db_session.add(f)
    db_session.flush()
    row, created = flow_review(db_session, f)
    assert created and row.context['order_no'] is None
    assert row.context['related_order_no'] == merchant
    row.context = dict(row.context, order_no=merchant, prior_evidence={'status': 'review'})
    for sales in ['sale1', None]:
        f.platform_order_no = sales
        db_session.flush()
        updated, created = flow_review(db_session, f)
        assert updated.id == row.id and not created and updated.status == 'open'
        assert updated.context['order_no'] == sales
        assert updated.context['related_order_no'] == merchant == f.related_order_no
        assert updated.context['prior_evidence'] == {'status': 'review'}


def test_open_count_split_retains_all_alerts(db_session):
    db = db_session
    for n, (kind, severity, status) in enumerate([
        ("finance_flow_review", "warning", "open"), ("other", "error", "open"),
        ("finance_flow_review", "info", "open"), ("finance_flow_review", "warning", "resolved")
    ]):
        db.add(DataException(source_table="x", source_pk=str(n), exception_type=kind,
                             status=status, severity=severity, description="核对"))
    db.flush()
    assert open_count(True, db) == {"count": 2, "flow_reviews": 1}
    assert open_count(False, db) == {"count": 3, "flow_reviews": 2}
