from datetime import date
from decimal import Decimal
from io import BytesIO

import pytest
from fastapi import HTTPException
from openpyxl import Workbook

from app.api import factory_orders, orders
from app.models.factory_recon_item import FactoryReconItem
from app.models.order import Order, OrderDetail, FactoryOrder
from app.services import factory_bill_import_service as bill
from app.services import factory_recon_import_service as recon
from app.services import order_cost_service, order_financials as fin, sales_analytics
from app.services import merged_factory_cost as merged
from app.services.order_purchase_facts import sales_projections

P = "5120000000000000001"
A = "5120000000000000002"
B = "5120000000000000003"
C = "5120000000000000004"


def seed(db):
    order = Order(order_no=P, product_name="中件家具定制,小件家具定制,差价邮费补拍专链",
                  platform="淘宝", status="paid", qty=869, paid_amount=Decimal("11981.20"),
                  order_date=date.today())
    db.add(order)
    db.flush()
    fo = FactoryOrder(factory_order_no="内部号2095", platform_order_no=P, source_order_id=order.id,
                      order_date=date.today(), qty=869)
    db.add(fo)
    for key, sku, qty in [(P, None, 869), (A, "小件家具定制", 1), (B, "中件家具定制", 3),
                          (C, "差价邮费补拍专链", 865)]:
        db.add(OrderDetail(order_no=P, sub_order_no=key, source="import", qty=qty, sku_name=sku,
                           product_name=sku, factory_no=994 if key == A else None,
                           factory_delivery_state="sent" if key == A else "merged" if key != P else None,
                           factory_delivery_key=f"merged:{A}:994" if key in (B, C) else None))
    db.commit()
    return order, fo


def sheet(*rows, title="12月"):
    wb = Workbook()
    ws = wb.active
    ws.title = title
    ws.append(["订单号", "追加订单号1", "详情", "价格", "数量", "下单时间"])
    for row in rows:
        ws.append([*row, 1, date.today()])
    output = BytesIO()
    wb.save(output)
    return output.getvalue()


@pytest.mark.parametrize("first", ["bill", "recon"])
@pytest.mark.parametrize("reverse", [True, False])
def test_both_excel_paths_one_total(db_session, first, reverse):
    db = db_session
    o, fo = seed(db)
    items = [(B, A, "中件", 800), (P, C, "小件", 800), (A, P, "小件", 800)]
    if reverse:
        items.reverse()
    data = sheet(*items)
    assert orders.get_cost_breakdown(o.id, db).cost_incomplete
    if first == "bill":
        assert bill.import_bill(db, data)["updated"] == 1
    else:
        assert recon.import_factory_recon_xlsx(db, data).inserted == 2
        db.commit()
    assert fo.factory_bill_amount == o.actual_cost == 1600
    again = sheet(*reversed(items), title="年结汇总")
    assert not recon.import_factory_recon_xlsx(db, again).inserted
    assert bill.import_bill(db, again)["unchanged"] == 1
    assert db.query(FactoryReconItem).count() == 2
    assert db.query(FactoryOrder).count() == 1
    assert all(r.order_no == P and r.order_date == date.today() for r in db.query(FactoryReconItem))
    assert B in db.query(FactoryReconItem).filter_by(detail="中件").one().remark
    assert fo.factory_bill_amount == fin.physical_cost(o) == 1600
    assert fin.factory_cost_view(o)["wood"] == 1600
    assert orders.get_cost_breakdown(o.id, db).total_cost == 1600
    assert order_cost_service.recompute_and_save(db, o).qty == 1
    assert o.theoretical_cost is None and o.qty == 869
    coef = fin.load_coefficients(db)
    assert sum(sales_analytics._profit_for(r, coef, Decimal(0))[3]
               for r in sales_projections(db, [o])) == 1600
    assert recon.import_factory_recon_xlsx(db, sheet((C, P, "配套柜", 125))).inserted == 1
    assert fo.factory_bill_amount == o.actual_cost == 1725
    assert bill.import_bill(db, data)["unchanged"] == 1
    assert fo.factory_bill_amount == o.actual_cost == 1725


def test_manual_link_and_expenses_once(db_session):
    db = db_session
    o, fo = seed(db)
    o.actual_parts, o.actual_packing = 120, 40
    o.actual_logistics = o.actual_freight = 50
    o.actual_install = o.install_fee = 30
    db.commit()
    assert fin.physical_cost(o) == Decimal("10184.02")
    assert fin.factory_cost_view(o)["unallocated"] == Decimal("10184.02")
    assert fin.factory_cost_view(o)["parts"] == 0
    assert fin.cost_breakdown(o, fin.load_coefficients(db))["total"] == (
        Decimal("10184.02") + fin.platform_deduction(o, fin.load_coefficients(db))
        + fin.order_tax(o, fin.load_coefficients(db)))
    factory_orders.reconcile_factory_order(fo.factory_order_no, factory_orders.ReconcileIn(
        factory_bill_amount=1000), db)
    assert o.actual_cost == fo.factory_bill_amount == 1000
    assert fin.cost_breakdown(o, fin.load_coefficients(db))["physical"] == 1240
    breakdown = fin.cost_breakdown(o, fin.load_coefficients(db))
    assert breakdown["freight"] == breakdown["install_upstairs"] == 0
    assert fin.factory_cost_view(o)["product"] == 1160
    assert recon.import_factory_recon_xlsx(db, sheet((B, None, "整单", 1000))).inserted == 1
    assert o.actual_cost == fo.factory_bill_amount == 1000
    with pytest.raises(HTTPException, match="明细"):
        factory_orders.reconcile_factory_order(fo.factory_order_no, factory_orders.ReconcileIn(
            factory_bill_amount=800), db)
    with pytest.raises(HTTPException, match="补差"):
        factory_orders.reconcile_factory_order(fo.factory_order_no, factory_orders.ReconcileIn(
            factory_cost_type="same_order_topup", related_primary_order_no=A), db)
    with pytest.raises(HTTPException, match="合并"):
        orders.update_order(o.id, orders.OrderUpdate(actual_cost=20), db)
    assert o.actual_cost == fo.factory_bill_amount == 1000


@pytest.mark.parametrize("bad", [
    (C, A, "柜体", 225), (B, None, "整单", 240), (B, None, "补差", -10),
    (B, "5129999999999999999", "跨单", 20), (B, None, "柜门", "待核")])
def test_conflict_blocks_entire_group(db_session, bad):
    db = db_session
    o, fo = seed(db)
    data = sheet((A, P, "柜体", 220), bad)
    assert bill.import_bill(db, data)["unmatched_count"]
    assert recon.import_factory_recon_xlsx(db, data).errors
    assert fo.factory_bill_amount is o.actual_cost is None
    assert not db.query(FactoryReconItem).count()


def test_dry_run_paid_and_ambiguous(db_session):
    db = db_session
    o, fo = seed(db)
    data = sheet((B, None, "柜体", 500))
    assert bill.import_bill(db, data, dry_run=True)["updated"] == 1
    assert o.actual_cost is fo.factory_bill_amount is None
    assert not db.query(FactoryReconItem).count()
    fo.payment_status = "paid"
    db.commit()
    assert bill.import_bill(db, data)["unmatched_count"] == 1
    assert o.actual_cost is fo.factory_bill_amount is None
    fo.payment_status = "unpaid"
    db.add(FactoryOrder(factory_order_no="第二个号", platform_order_no=P))
    db.commit()
    assert recon.import_factory_recon_xlsx(db, data).errors
    assert not db.query(FactoryReconItem).count()


def test_wrong_reference_or_new_independent_product(db_session):
    db = db_session
    o, fo = seed(db)
    assert merged.cost_group(db, o)
    row = db.query(OrderDetail).filter_by(sub_order_no=B).one()
    row.factory_delivery_key = "merged:other:994"
    db.flush()
    assert not merged.cost_group(db, o)
    row.factory_delivery_key = f"merged:{A}:994"
    db.add(OrderDetail(order_no=P, sub_order_no="new", source="import", sku_name="标准柜"))
    db.flush()
    assert not merged.cost_group(db, o)
    assert bill.import_bill(db, sheet((B, None, "中件", 10)))["unmatched_count"] == 1
    assert o.actual_cost is fo.factory_bill_amount is None


def test_split_never_adds_children_again_and_manual_amount_is_protected(db_session):
    from app.services import factory_recon_service as overview
    db = db_session
    o, fo = seed(db)
    rows = overview.preview_from_orders(db)["rows"]
    assert rows[0]["payable"] is None and "待工厂账单" in rows[0]["payable_source"]
    data = sheet((A, C, "柜体", 750))
    assert recon.import_factory_recon_xlsx(db, data).inserted == 1
    parent = db.query(FactoryReconItem).one()
    db.add(FactoryReconItem(order_no=P, source="split", settle_price=300, parent_item_id=parent.id))
    db.flush()
    assert recon.backfill_order_actual_cost(db) == 0
    assert fo.factory_bill_amount == o.actual_cost == 750
    assert bill.import_bill(db, sheet((C, A, "另项", 100)))["unmatched_count"] == 1
    assert fo.factory_bill_amount == o.actual_cost == 750


def test_aliases_do_not_merge_conflicting_source_documents(db_session):
    db = db_session
    o, fo = seed(db)
    result = bill._apply(db, [bill.BillLine(order_no=no, product="柜体", price=Decimal("550"),
                       metadata={"doc_no": doc}) for no, doc in [(A, "a"), (B, "b")]])
    assert len(result["unmatched"]) == 2
    assert o.actual_cost is fo.factory_bill_amount is None
    assert not db.query(FactoryReconItem).count()


@pytest.mark.parametrize("paid,refund,expected", [
    ("8580", "0", "7293"), ("5065.56", "0", "4305.73"), ("11981.20", "0", "10184.02"),
    ("4723", "0", "4014.55"), ("8580", "580", "6800")])
def test_whole_order_reserve_once(db_session, paid, refund, expected):
    o, fo = seed(db_session)
    o.paid_amount = Decimal(paid)
    o.refund_amount = Decimal(refund)
    db_session.flush()
    assert order_cost_service.recompute_and_save(db_session, o).total_cost == Decimal(expected)
    assert fin.physical_cost(o) == Decimal(expected)
    assert fo.factory_bill_amount is o.actual_cost is None
    assert merged.estimate(o) == Decimal(expected)
    view = factory_orders.list_factory_orders(None, None, False, False, None, None, db_session)
    assert view["rows"][0]["merged_estimate"] == float(expected)
    assert view["summary"]["unpaid_sum"] == 0 and not view["rows"][0]["reconciled"]
    assert fin.factory_cost_view(o)["estimated"]
    o.refund_amount = o.paid_amount
    assert merged.estimate(o) is None
