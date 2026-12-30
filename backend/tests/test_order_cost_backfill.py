# -*- coding: utf-8 -*-
"""#30 全自动成本兜底: 类目/全店成本率动态算 + 缺SKU成本订单按销售额×率兜底 + 写异常。"""
from datetime import date
from decimal import Decimal

from sqlalchemy import select

from app.models.exception import DataException
from app.models.order import Order
from app.models.pricing import PricingSku
from app.models.product import Product
from app.services import order_cost_service as ocs


def test_category_ratio_sales_fallback_and_exception(db_session):
    db = db_session
    db.add(Product(code="PPS11111111111", name="测试餐桌", category="餐桌"))
    db.add(PricingSku(product_code="PPS11111111111", sku_code="S1", sku="基础",
                      accounting_cost=Decimal("600"), factory_cost=Decimal("500")))
    # 一笔有成本的正式单 → 餐桌成本率 = 600/1000 = 0.6
    db.add(Order(platform="淘宝", order_no="C1", product_code="PPS11111111111", sku_code="S1",
                 qty=1, order_date=date(2026, 6, 1), status="paid",
                 paid_amount=Decimal("1000"), theoretical_cost=Decimal("600")))
    # 一笔无产品编码、无成本的单 → 按 实付×率 兜底
    db.add(Order(platform="淘宝", order_no="N1", product_code=None,
                 qty=1, order_date=date(2026, 6, 2), status="paid",
                 paid_amount=Decimal("2000")))
    db.flush()

    ratios = ocs.category_cost_ratios(db, min_orders=1)
    assert ratios["_store"] == 0.6
    assert ratios.get("餐桌") == 0.6

    res = ocs.auto_cost_backfill(db)

    # N1 无编码 → 全店率0.6 兜底: 2000×0.6 = 1200
    n1 = db.execute(select(Order).where(Order.order_no == "N1")).scalar_one()
    assert n1.theoretical_cost is not None and float(n1.theoretical_cost) == 1200.0
    # C1 已有成本, 不动
    c1 = db.execute(select(Order).where(Order.order_no == "C1")).scalar_one()
    assert float(c1.theoretical_cost) == 600.0
    # 写了缺成本异常
    exc = db.execute(select(DataException).where(
        DataException.source_table == "orders",
        DataException.exception_type == "cost_missing_estimated",
        DataException.source_pk == "N1")).scalar_one_or_none()
    assert exc is not None and exc.status == "open"
    assert res["estimated_by_ratio"] >= 1


def test_estimated_exception_auto_resolves_when_actual_cost_entered(db_session):
    db = db_session
    db.add(Order(platform="淘宝", order_no="N2", product_code=None,
                 qty=1, order_date=date(2026, 6, 2), status="paid",
                 paid_amount=Decimal("1000")))
    # 给个有成本单撑起全店率
    db.add(Order(platform="淘宝", order_no="C2", product_code=None,
                 qty=1, order_date=date(2026, 6, 1), status="paid",
                 paid_amount=Decimal("1000"), theoretical_cost=Decimal("500")))
    db.flush()
    ocs.auto_cost_backfill(db)
    assert db.execute(select(DataException).where(
        DataException.source_pk == "N2", DataException.status == "open")).scalar_one_or_none()

    # 人工补了实际成本 → 再跑应自动关闭异常
    n2 = db.execute(select(Order).where(Order.order_no == "N2")).scalar_one()
    n2.actual_cost = Decimal("450")
    db.flush()
    ocs.auto_cost_backfill(db)
    ex = db.execute(select(DataException).where(DataException.source_pk == "N2")).scalar_one()
    assert ex.status == "resolved"


def _seed_store_ratio(db):
    """撑起全店成本率(避免 ratios 为空), 一笔正式有成本单。"""
    db.add(Order(platform="淘宝", order_no="BASE", product_code=None,
                 qty=1, order_date=date(2026, 6, 1), status="paid",
                 paid_amount=Decimal("1000"), theoretical_cost=Decimal("600")))


def test_refund_and_old_orders_skip_estimate_and_exception(db_session):
    """退款单 / 关闭单 / 2026 前旧单: 不按率估算成本, 不进缺成本异常 (用户拍板 2026-06-17)。"""
    db = db_session
    _seed_store_ratio(db)
    # 退款单(refund_status 含「退款」)
    # 全额退款(2026-06-24 口径: 只跳全额退款, refund_status 单独不再跳, 防误伤部分退款)
    db.add(Order(platform="淘宝", order_no="R1", product_code=None, qty=1,
                 order_date=date(2026, 6, 2), status="paid",
                 paid_amount=Decimal("2000"), refund_status="退款成功",
                 refund_amount=Decimal("2000")))
    # 全额退款单(退款额 ≥ 实付×0.9)
    db.add(Order(platform="淘宝", order_no="R2", product_code=None, qty=1,
                 order_date=date(2026, 6, 2), status="paid",
                 paid_amount=Decimal("1000"), refund_amount=Decimal("1000")))
    # 关闭/取消单
    db.add(Order(platform="淘宝", order_no="R3", product_code=None, qty=1,
                 order_date=date(2026, 6, 2), status="cancelled",
                 paid_amount=Decimal("1500")))
    # 2026 年以前旧单
    db.add(Order(platform="淘宝", order_no="R4", product_code=None, qty=1,
                 order_date=date(2025, 12, 20), status="paid",
                 paid_amount=Decimal("1800")))
    db.flush()

    res = ocs.auto_cost_backfill(db)

    for no in ("R1", "R2", "R3", "R4"):
        o = db.execute(select(Order).where(Order.order_no == no)).scalar_one()
        assert o.theoretical_cost in (None, Decimal("0")), f"{no} 不应被估算成本"
        ex = db.execute(select(DataException).where(
            DataException.source_table == "orders",
            DataException.source_pk == no)).scalar_one_or_none()
        assert ex is None, f"{no} 不应进缺成本异常"
    assert res["skipped_refund_old"] >= 4


def test_existing_exception_resolved_for_refund_order(db_session):
    """历史已生成的缺成本异常, 若其订单属退款/旧单 → 自动关闭并清掉估算成本。"""
    db = db_session
    _seed_store_ratio(db)
    db.add(Order(platform="淘宝", order_no="RX", product_code=None, qty=1,
                 order_date=date(2026, 6, 2), status="paid",
                 paid_amount=Decimal("2000"), refund_status="退货退款",
                 refund_amount=Decimal("2000"),  # 全额退款(2026-06-24 口径才跳过)
                 theoretical_cost=Decimal("1200")))  # 上一版误估的成本
    db.add(DataException(
        source_table="orders", source_pk="RX",
        exception_type="cost_missing_estimated", severity="warning", status="open",
        description="历史误报"))
    db.flush()

    ocs.auto_cost_backfill(db)

    ex = db.execute(select(DataException).where(DataException.source_pk == "RX")).scalar_one()
    assert ex.status == "resolved"
    rx = db.execute(select(Order).where(Order.order_no == "RX")).scalar_one()
    assert rx.theoretical_cost is None  # 误估成本已清


def test_multi_cost_alert_requires_exact_sku_qty_day_and_no_unallocated_refund(db_session):
    from app.models.order import OrderDetail
    from app.services.pricing_version_service import record_dated_change
    db = db_session
    order = Order(platform="淘宝", order_no="proof", qty=1, order_date=date(2026,10,28),
                  status="signed", paid_amount=100, refund_amount=0, theoretical_cost=35)
    alert = DataException(exception_type="cost_missing_estimated", source_table="orders",
                          source_pk="proof", status="open", severity="warning", description="original")
    db.add_all([Product(code="P100",name="桌"),order,alert])
    for k, val, qty in [("A",15,1),("B",10,2)]:
        sku = PricingSku(product_code="P100",sku_code=k,sku=k,physical_cost=Decimal(val))
        line = OrderDetail(order_no="proof",sub_order_no=k,source="import",sku_code=k,
                           product_code="P100",line_status="signed",amount=50,qty=qty)
        db.add_all([sku,line])
    db.flush()
    record_dated_change(db, sku, date(2026,10,29))
    sku.physical_cost = Decimal(500)
    db.flush()
    assert ocs._multi_product_cost(db, order) == 35  # A 无历史版本，不借 B 的历史成本
    assert len(ocs._exact_child_estimate(db,order)) == 2
    for obj,attr,value in [(order,"order_date",date(2026,10,29)),(order,"refund_amount",1),
            (line,"sku_code","unknown"),(line,"qty",0),(line,"amount",49),
            (order,"theoretical_cost",34),(line,"product_code","other")]:
        old = getattr(obj,attr)
        setattr(obj,attr,value)
        db.flush()
        assert not ocs._exact_child_estimate(db,order)
        setattr(obj,attr,old)
    db.flush()
    assert ocs._flag_cost_exceptions(db,[])["resolved"] == 1
    db.flush()
    assert alert.status == "resolved" and len(alert.context["verified_child_pricing"]) == 2
    assert order.theoretical_cost == 35 and order.actual_cost is None
    assert not ocs._flag_cost_exceptions(db,[])["resolved"]


def test_unpriced_child_cannot_borrow_sibling_cost_or_wood(db_session):
    from app.models.order import OrderDetail
    db = db_session
    order = Order(platform="淘宝", order_no="gap", order_date=date(2026,10,28),
                  status="signed", paid_amount=500, theoretical_cost=123, est_parts=30)
    db.add_all([order, Product(code="P200",name="餐桌"),
                PricingSku(product_code="P200",sku_code="A",sku="A",physical_cost=100,
                           wood_cost=60,external_parts_cost=20),
                PricingSku(product_code="P200",sku_code="B",sku="B")])
    for k in ["A","B"]:
        line = OrderDetail(order_no="gap",sub_order_no=k,source="import",qty=1,
                           product_code="P200",sku_code=k,line_status="signed",amount=250)
        db.add(line)
    db.flush()
    for code in ("B", None, "UNKNOWN"):
        line.sku_code = code
        db.flush()
        assert ocs._multi_product_cost(db,order) is None
        assert ocs._multi_product_wood(db,order) is None
        assert ocs._multi_product_parts(db,order) is None
        assert not ocs.recompute_and_save(db,order).resolved
        assert order.theoretical_cost == 123 and order.est_parts == 30
