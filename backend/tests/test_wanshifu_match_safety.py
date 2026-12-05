"""Known installation mismatch: reject new guesses, review old links without rewriting money."""
from datetime import date, datetime, timezone
from decimal import Decimal

import pytest

from app.models.finance import WanshifuOrder
from app.models.marketing import AfterSales
from app.models.order import Order
from app.services import wanshifu_order_service as service


def pair(db, *, method=None, bound=False):
    order = Order(platform="淘宝", order_no="T-safe", qty=1, status="shipped",
                  order_date=date(2026, 3, 1), product_name="实木床", sku="1.8米",
                  customer_name="测试同名", customer_phone="13800000001",
                  customer_address="浙江省杭州市西湖区测试路18号101室")
    bill = WanshifuOrder(wsf_order_no="W-safe", status="交易成功", service_type="家具|安装",
                         product_category="床类-实木床", customer_name="测试同名",
                         customer_phone="13800000001", province="浙江省", city="杭州市",
                         district="西湖区", address="测试路18号101室",
                         created_time=datetime(2026, 3, 5), finished_time=datetime(2026, 3, 6),
                         service_fee=Decimal("428"), net_amount=Decimal("428"),
                         matched_order_no=order.order_no if bound else None, match_method=method)
    db.add_all([order, bill])
    db.flush()
    return order, bill


@pytest.mark.parametrize("field,value,reason", [
    ("order_date", date(2026, 7, 8), "淘宝下单晚于"),
    ("order_date", None, "缺下单"),
    ("status", "cancelled", "取消"),
    ("product_name", "榉木样块", "木样/样块"),
    ("sku", "樱桃木小样", "木样/样块"),
    ("customer_phone", "13900000002", "电话"),
    ("customer_phone", "13800000001-1234", "分机"),
    ("customer_address", "江苏省苏州市园区测试路18号101室", "省市"),
    ("customer_address", "浙江省杭州市西湖区另一条路99号202室", "门牌"),
])
def test_existing_heuristic_conflicts_are_readonly(db_session, field, value, reason):
    order, bill = pair(db_session, method="name_unique", bound=True)
    setattr(order, field, value)
    order.actual_install = Decimal("428")
    db_session.flush()
    result = service.review_match(bill, order)
    assert not result["allow_cost_write"]
    assert any(reason in r for r in result["reasons"])
    counts = service.match_orders(db_session, only_unmatched=False)
    assert counts["pending_review"] == 1
    assert bill.matched_order_no == "T-safe" and bill.match_method == "name_unique"
    assert order.actual_install == Decimal("428")


def test_real_shape_future_cancelled_sample_is_not_newly_matched(db_session):
    order, bill = pair(db_session)
    order.order_date = date(2026, 7, 8)
    order.status, order.product_name = "cancelled", "榉木样块"
    order.customer_phone, order.customer_address = "13900000002", "广东省深圳市另一条路99号"
    result = service.match_orders(db_session)
    assert bill.matched_order_no is None
    assert bill.match_method == "needs_review"
    assert result["pending_review"] == 1
    assert "晚于" in bill.match_note and "取消" in bill.match_note and "木样" in bill.match_note


@pytest.mark.parametrize("city", [None, "杭州市"])
def test_unique_name_or_city_alone_is_not_identity(db_session, city):
    order, bill = pair(db_session)
    bill.customer_phone, bill.city, bill.address, bill.district = None, city, None, None
    service.match_orders(db_session)
    assert bill.matched_order_no is None
    assert "缺相同详细" in bill.match_note


def test_same_detailed_address_and_name_can_support_match(db_session):
    order, bill = pair(db_session)
    bill.customer_phone = None
    service.match_orders(db_session)
    assert bill.matched_order_no == order.order_no
    assert bill.match_method == "name_city"


def test_official_region_suffix_differences_are_not_conflicts(db_session):
    order, bill = pair(db_session)
    bill.province, bill.city = "浙江", "杭州"
    order.customer_address = "中国 浙江省 杭州市 西湖区 测试路18号101室"
    assert service.review_match(bill, order, method="phone_full")["allow_cost_write"]
    assert service.review_match(bill, order, method="name_city")["allow_cost_write"]


def test_shared_virtual_phone_different_extensions_do_not_match(db_session):
    order, bill = pair(db_session)
    order.customer_phone, bill.customer_phone = "13800000001-001", "13800000001-002"
    service.match_orders(db_session)
    assert bill.matched_order_no is None
    assert "分机" in bill.match_note


def test_masked_phone_is_unknown_not_full_phone_identity(db_session):
    order, bill = pair(db_session)
    order.customer_phone = bill.customer_phone = "138****0001"
    bill.address = None
    service.match_orders(db_session)
    assert bill.matched_order_no is None
    assert "缺相同详细" in bill.match_note


def test_masked_phone_does_not_hide_exact_tracking_evidence(db_session):
    order, bill = pair(db_session)
    order.customer_phone = bill.customer_phone = "138****0001"
    order.tracking_no = bill.tracking_no = "TEST-TRACK-123"
    bill.address = None
    service.match_orders(db_session)
    assert bill.matched_order_no == order.order_no and bill.match_method == "track"


def test_phone_format_normalization_preserves_extension(db_session):
    order, bill = pair(db_session)
    order.customer_phone, bill.customer_phone = "+86 13800000001转1234", "13800000001-1234"
    service.match_orders(db_session)
    assert bill.matched_order_no == order.order_no and bill.match_method == "phone_full"


def test_china_date_and_duplicate_valid_candidates(db_session):
    order, bill = pair(db_session)
    order.order_date = date(2026, 3, 5)
    bill.created_time = datetime(2026, 3, 4, 17, tzinfo=timezone.utc)
    assert service.review_match(bill, order, method="phone_full")["allow_cost_write"]
    bill.created_time = datetime(2026, 3, 5, 1)  # SQLite timezone roundtrip is not the date-conversion test.
    db_session.add(Order(platform="淘宝", order_no="T-second", qty=1, status="shipped",
                         order_date=date(2026, 3, 1), customer_phone="13800000001"))
    db_session.flush()
    service.match_orders(db_session)
    assert bill.match_method == "multi" and bill.matched_order_no is None


@pytest.mark.parametrize("method", ["manual", "remark"])
def test_explicit_references_survive_recheck_and_closed_rule_still_wins(db_session, method):
    order, bill = pair(db_session, method=method, bound=True)
    order.order_date, order.status = date(2026, 7, 8), "cancelled"
    service.match_orders(db_session, only_unmatched=False)
    assert bill.matched_order_no == order.order_no and bill.match_method == method
    assert service.review_match(bill, order)["state"] == "explicit_reference"
    bill.status = "交易关闭（自动关单）"
    service.match_orders(db_session)
    assert bill.matched_order_no is None and bill.match_method == "closed"


@pytest.mark.parametrize("service_type", ["家具|安装", "家具|维修"])
def test_suspect_old_link_cannot_create_new_costs(db_session, service_type):
    from app.services.aftersales_auto_service import create_from_wanshifu
    from app.services.order_fee_actual_service import sync_fee_components
    order, bill = pair(db_session, method="name_unique", bound=True)
    order.order_date = date(2026, 7, 8)
    bill.service_type = service_type
    assert create_from_wanshifu(db_session) == 0
    sync_fee_components(db_session, order_nos=[order.order_no])
    assert order.install_fee is None and order.actual_install is None
    assert db_session.query(AfterSales).count() == 0
    order.install_fee, order.actual_install = Decimal("428"), Decimal("428")
    sync_fee_components(db_session, order_nos=[order.order_no])
    assert order.install_fee == order.actual_install == Decimal("428")
    assert bill.matched_order_no == order.order_no


def test_valid_auto_link_still_writes_cost_once(db_session):
    from app.services.aftersales_auto_service import create_from_wanshifu
    from app.services.order_fee_actual_service import sync_fee_components
    order, bill = pair(db_session)
    service.match_orders(db_session)
    assert create_from_wanshifu(db_session) == 1
    assert create_from_wanshifu(db_session) == 0
    sync_fee_components(db_session, order_nos=[order.order_no])
    assert order.actual_install == Decimal("428")


def test_export_reviews_old_link_without_database_changes(db_session):
    order, bill = pair(db_session, method="name_unique", bound=True)
    order.order_date = date(2026, 7, 8)
    db_session.flush()
    data = list(service.build_annotated_workbook(db_session).active.values)
    assert data[1][-2] == "待复核" and "晚于" in data[1][-1]
    assert not db_session.dirty
    assert bill.matched_order_no == order.order_no
