from datetime import date
from decimal import Decimal
import pytest
from app.models.order import Order
from app.models.exception import DataException
from app.models.factory_recon_item import FactoryReconItem
from app.services.data_quality_service import scan_factory_bill_on_dead_order
from app.services.exception_recheck_service import _check_factory_bill_on_dead_order
from app.services.sales_analytics import BARTER_REPORT_MARKER, REFUND_COST_REPORT_MARKER


@pytest.mark.parametrize("change,expected", [
    ({}, 0),
    ({"status": "shipped", "remark": REFUND_COST_REPORT_MARKER}, 0),
    ({"status": "cancelled"}, 1),
    ({"status": "closed"}, 1),
    ({"is_refill": True}, 1),
    ({"remark": "退货待验收"}, 1),
    ({"actual_cost": None}, 1),
    ({"actual_cost": 461}, 1),
    ({"order_date": None}, 1),
    ({"refund_amount": 1001}, 1),
    ({"refund_amount": 991}, 1),
    ({"remark": "", "refund_amount": 200}, 0),
])
def test_refund_factory_review_matches_current_cost(db_session, change, expected):
    db = db_session
    data = dict(order_no="888112233", platform="淘宝", status="signed", qty=1, product_name="柜子",
                order_date=date(2026, 5, 10), paid_amount=1000, refund_amount=1000,
                actual_cost=460, remark=BARTER_REPORT_MARKER)
    o = Order(**{**data, **change})
    db.add_all([o, FactoryReconItem(order_no=o.order_no, settle_price=Decimal("460"))])
    db.flush()
    case = DataException(source_table="orders", source_pk=str(o.id),
                         exception_type="factory_bill_on_dead_order", context={"order_no":o.order_no})
    assert scan_factory_bill_on_dead_order(db) == expected
    db.flush()
    assert bool(_check_factory_bill_on_dead_order(db, case)) == bool(expected)
    if expected:
        row = db.query(DataException).filter_by(exception_type="factory_bill_on_dead_order").one()
        assert "已被排除" not in row.description
    db.add(FactoryReconItem(order_no=o.order_no, settle_price=Decimal("10")))
    db.flush()
    if o.refund_amount == 1000:
        assert _check_factory_bill_on_dead_order(db, case)
