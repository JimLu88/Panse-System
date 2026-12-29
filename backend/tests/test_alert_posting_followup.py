from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import patch
from app.models.alert import Alert
from app.models.order import PartPurchase
from app.services import data_freshness_service as freshness, factory_order_service as factory


def add(db, number, kind=None, amount=None, tracking=None):
    item = PartPurchase(purchase_no=number, purchase_type=kind,
        purchase_date=date.today() - timedelta(days=2), supplier="S",
        material_code="M", material_name="木方", tracking_no=tracking, amount=amount)
    db.add(item)
    db.flush()
    return item


def test_exclude_negative_discount_only(db_session):
    db = db_session
    add(db, "discount", "优惠调整", Decimal("-65"))
    add(db, "paid", "优惠调整", Decimal("65"))
    add(db, "unknown", "优惠调整")
    add(db, "other", "配件采购", Decimal("-65"))
    add(db, "delivery", tracking="tracking")
    add(db, "spaces", tracking=" ")
    for _ in range(2):
        assert factory.check_missing_tracking(db)["missing_tracking_count"] == 4
    assert db.query(Alert).count() == 4
    assert {a.dedupe_key for a in db.query(Alert)} == {
        "missing_tracking:" + n for n in ("paid","unknown","other","spaces")}


def test_old_notice_closes_only_on_evidence(db_session):
    db = db_session
    rows = [add(db, str(i)) for i in range(6)]
    factory.check_missing_tracking(db)
    notices = {a.dedupe_key.split(":")[-1]: a for a in db.query(Alert)}
    db.delete(rows[0])
    rows[1].tracking_no = "SF123456789012"
    rows[2].purchase_type = "优惠调整"
    rows[2].amount = Decimal("-65")
    rows[3].payment_status = "paid"
    notices["4"].title = "人工保留"
    db.delete(rows[4])
    rows[5].purchase_no = " 5 "
    db.flush()
    factory.check_missing_tracking(db)
    assert [notices[str(i)].resolved_by for i in range(3)] == [
        "system:purchase_no_longer_present","system:tracking_recorded","system:discount_no_shipment"]
    assert all(notices[str(i)].resolved_at is None for i in (3,4,5))
    assert rows[2].amount == -65 and rows[2].tracking_no is None


def test_no_sentinel_age_in_alert_or_summary(db_session):
    db = db_session
    with patch("app.services.notify_service.notify") as notify:
        freshness.check_and_remind(db)
        summary = notify.call_args.args[1]
    assert "9999" not in summary and "暂无导入日期" in summary
    assert "支付宝流水" not in summary
    assert db.query(Alert).count() > 0
    assert all("9999" not in a.body for a in db.query(Alert))
    assert "已 41 天" in freshness._history("物流账单",date.today()-timedelta(days=41),41,"导入")
