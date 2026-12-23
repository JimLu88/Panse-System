from datetime import date
from decimal import Decimal

import pytest

from app.models.order import Order, OrderDetail
from app.services import factory_dispatch_feishu_service as dispatch
from app.services import factory_forward_service as forward
from app.services import order_line_delivery_service as delivery
from app.services import taobao_order_import as importer
from app.services import taobao_listing_service


@pytest.mark.parametrize("options", [
    [("中件家具定制", 1), ("差价邮费补拍专链", 2012)],
    [("小件家具定制", 1), ("中件家具定制", 3), ("差价邮费补拍专链", 865)],
    [("中件家具定制", 1), ("小件家具定制", 1)],
])
def test_confirmed_merge_survives_reimport_without_collapsing_other_skus(db_session, options):
    db = db_session
    order = Order(order_no="parent", platform="淘宝", order_date=date.today(),
                  status="paid", paid_amount=Decimal("3500"))
    db.add(order)
    db.flush()
    resolver = taobao_listing_service.build_resolver(db)
    rows = [dict(sub_order_no=str(i + 1), product_name=name, sku=name,
                 qty=qty, amount=Decimal("500"), status_text="买家已付款")
            for i, (name, qty) in enumerate(options)]

    def ingest(batch):
        importer._persist_order_lines(db, order.order_no, batch, resolver,
                                      enable_factory_delivery=True)
        db.flush()

    ingest(rows)
    lines = db.query(OrderDetail).order_by(OrderDetail.id).all()
    # Merely having several links does not establish a merge.
    assert len(delivery.active_lines(db, order.order_no)) == len(options)
    keep = lines[0]
    keep.factory_no = 372
    keep.factory_delivery_state = "sent"
    keep.factory_delivery_message_id = "om_kept"
    for line in lines[1:]:
        line.factory_delivery_state = "merged"
        line.factory_delivery_key = "merged:1:372"
        line.factory_delivery_message_id = "om_recalled_" + str(line.id)
        line.factory_delivery_required = False
    db.flush()
    ingest(rows[::-1])
    ingest(rows)
    assert [(r.sku_name, r.qty) for r in lines] == options
    assert all(not r.factory_delivery_required and r.factory_no is None
               and r.factory_delivery_state == "merged" for r in lines[1:])
    assert delivery.active_lines(db, order.order_no) == [keep]
    assert delivery.expected_active_lines(db) == [keep]
    assert [r[1] for r in forward.order_targets(db, order)] == [keep]
    assert [r["子订单号"] for r in dispatch.build_rows(db)] == ["1"]
    # A later report can still correct a price or introduce another real product.
    ingest([dict(rows[1], amount=Decimal("499")), dict(rows[0], sub_order_no="new",
            sku="床头柜标准", product_name="床头柜")])
    assert lines[1].amount == Decimal("499")
    assert {r.sub_order_no for r in delivery.active_lines(db)} == {"1", "new"}
