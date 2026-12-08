"""Exercise the shipping report entry point, not just its address helper."""
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.models.order import Order, OrderDetail
from app.services import taobao_order_import as importer
from tests.test_shipping_target_20261117 import workbook

NO = "3316569963241107867"
CLEAR = "广东省 东莞市 虎门镇龙眼 十五路60号A栋一楼3号门"
RAW = "广东省 东莞市 null 虎门镇龙眼 十五路60号A栋一楼3号门"


@pytest.mark.parametrize("before", [None, "广东省东莞市********", "浙江省杭州市西湖区文一路1号"])
def test_shipping_import_cleans_district_without_overwriting_clear_address(db_session, before):
    order = Order(order_no=NO, platform="淘宝", status="paid", qty=2,
                  paid_amount=Decimal("500.00"), actual_cost=Decimal("123.00"),
                  customer_name="已有姓名", customer_address=before)
    line = OrderDetail(order_no=NO, sub_order_no=NO, source="import", qty=2,
                       sku_name="原规格", factory_delivery_state="sent",
                       factory_delivery_message_id="existing-receipt")
    db_session.add_all([order, line]); db_session.commit()
    raw = workbook(values=[NO, "买家已付款", "柜", "洞石", "报表姓名", RAW, "13800000000"])
    assert importer.detect_report_role("shipping.xlsx", raw) == "shipping"
    for _ in range(2):
        report = importer.import_taobao_orders(db_session, "shipping.xlsx", raw)
        db_session.expire_all()
        assert not report.errors and report.updated == 1
        assert order.customer_address == (before if before and "*" not in before else CLEAR)
        assert not any("null" in warning for warning in report.warnings)
        assert (order.customer_name, order.qty, order.status, order.paid_amount, order.actual_cost) == (
            "已有姓名", 2, "paid", Decimal("500.00"), Decimal("123.00"))
        assert (line.qty, line.sku_name, line.factory_delivery_state, line.factory_delivery_message_id) == (
            2, "原规格", "sent", "existing-receipt")
        assert len(list(db_session.scalars(select(OrderDetail)))) == 1


@pytest.mark.parametrize("address", [
    "广东省 东莞市 null 大岭山镇",
    "测试市null测试路123号",
    "广东省 东莞市 null 虎门镇龙眼 十五路********",
    "广东省 东莞市 null",
    "广东省 东莞市 null 生活区",
    "广东省 东莞市 null 松山湖高新技术开发区管委会",
    "广东省 东莞市 null 松山湖管委会明诚****生活区",
])
def test_shipping_still_holds_incomplete_or_masked_addresses(db_session, address):
    raw = workbook(values=[NO, "买家已付款", "柜", "洞石", "姓名", address, "13800000000"])
    report = importer.import_taobao_orders(db_session, "shipping.xlsx", raw)
    db_session.expire_all()
    order = db_session.scalar(select(Order))
    assert not report.errors and order.customer_address is None
    assert order.qty == 0 and order.platform_field_state.get("shipping_only")
    assert not list(db_session.scalars(select(OrderDetail)))


def test_valid_shipping_address_does_not_create_purchase_quantity_or_child(db_session):
    raw = workbook(values=[NO, "买家已付款", "柜", "洞石", "姓名", RAW, "13800000000"])
    importer.import_taobao_orders(db_session, "shipping.xlsx", raw)
    db_session.expire_all()
    order = db_session.scalar(select(Order))
    assert order.customer_address == CLEAR
    assert order.qty == 0 and order.platform_field_state.get("shipping_only")
    assert not list(db_session.scalars(select(OrderDetail)))


def test_named_living_area_is_preserved_without_inventing_building_number(db_session):
    address = "广东省 东莞市 null 松山湖管委会明诚科技生活区(000000)"
    expected = "广东省 东莞市 松山湖管委会明诚科技生活区(000000)"
    raw = workbook(values=[NO, "买家已付款", "柜", "洞石", "姓名", address, "13800000000"])
    importer.import_taobao_orders(db_session, "shipping.xlsx", raw)
    db_session.expire_all()
    assert db_session.scalar(select(Order)).customer_address == expected
