import pytest
from app.models.order import Order, OrderDetail
from app.models.exception import DataException
from app.services.data_quality_service import scan_order_missing_cost


def setup_case(db):
    order = Order(order_no="8123456789", platform="淘宝", status="paid", qty=2)
    db.add(order)
    db.flush()
    children = [OrderDetail(order_no=order.order_no, source="import", qty=1, amount=75,
                            sub_order_no="line-" + k, product_name="餐桌") for k in "AB"]
    case = DataException(source_table="orders", source_pk=order.order_no,
                         exception_type="multi_child_cost_incomplete", description="待核各项成本")
    db.add_all([case, *children])
    db.flush()
    return order, children, case


def generic(db):
    return db.query(DataException).filter_by(exception_type="order_missing_cost",status="open").all()


def test_only_open_detailed_case_remains_until_closed(db_session):
    db = db_session
    order, _, case = setup_case(db)
    case.status = "resolved"
    db.flush()
    assert scan_order_missing_cost(db) == 1
    db.flush()
    old, = generic(db)
    case.status = "open"
    db.flush()
    for _ in range(2):
        assert scan_order_missing_cost(db) == 0
        db.flush()
        assert generic(db) == [] and case.status == "open"
    assert old.context["duplicate_of"] == case.id and old.context["cost_confirmed"] is False
    assert order.actual_cost is None and order.theoretical_cost is None
    case.status = "ignored"
    db.flush()
    assert scan_order_missing_cost(db) == 1
    db.flush()
    assert len(generic(db)) == 1


@pytest.mark.parametrize("reason", ["wrong_key", "wrong_table", "other_type", "resolved", "ignored",
                                    "refunded", "cancelled", "summary", "missing", "two", "info", "refill"])
def test_no_ambiguous_or_stale_suppression(db_session, reason):
    db = db_session
    order, rows, case = setup_case(db)
    if reason == "wrong_key": case.source_pk = str(order.id)
    if reason == "wrong_table": case.source_table = "order_details"
    if reason == "other_type": case.exception_type = "other"
    if reason in ("resolved", "ignored"): case.status = reason
    if reason == "refunded": rows[0].refund_amount = 75
    if reason == "cancelled": rows[0].line_status = "cancelled"
    if reason == "summary": rows[0].sub_order_no = order.order_no
    if reason == "missing": rows[0].sub_order_no = None
    if reason == "info": case.severity = "info"
    if reason == "refill": order.is_refill = True
    if reason == "two":
        db.add(DataException(source_table="orders",source_pk=order.order_no,
                             exception_type=case.exception_type,description="另一条记录"))
    db.flush()
    assert scan_order_missing_cost(db) == 1
    db.flush()
    assert len(generic(db)) == 1


@pytest.mark.parametrize("note", [{"order_no": "new"}, {"order_no": "8123456789", "manual": True}])
def test_preserve_conflicting_or_reviewed_generic(db_session, note):
    db = db_session
    order, _, _ = setup_case(db)
    db.add(DataException(source_table="orders",source_pk=str(order.id),context=note,
                         exception_type="order_missing_cost",description="保留已有核对"))
    db.flush()
    scan_order_missing_cost(db)
    db.flush()
    assert len(generic(db)) == 1
