from datetime import datetime, timedelta, timezone
from io import BytesIO
from types import SimpleNamespace

import pytest
from openpyxl import load_workbook
from sqlalchemy import select

from app.models.field_change import FieldChange
from app.models.order import Order, OrderDetail
from app.services import (factory_dispatch_feishu_service as fd, factory_sheet, shipping_label_service,
                          field_change_service, fulfillment_batch_service as batch,
                          order_sheet_archive_service as archive, taobao_order_import as importer)
from app.services.platform_field_provenance import recipient_pending
from tests.test_shipping_target_20261117 import workbook

NO = "3333333333333333333"
OLD = "广东省 广州市 天河区 测试路10号"
NEW = "海南省 海口市 美兰区 测试路20号"
AT = datetime.now(timezone.utc) - timedelta(minutes=8)


@pytest.fixture()
def existing(db_session):
    o = Order(order_no=NO, shop="测试店", platform="淘宝", status="paid", qty=1,
              customer_name="初始", customer_phone="13800000001", customer_address=OLD)
    line = OrderDetail(order_no=NO, sub_order_no=NO, source="import", qty=1,
                       factory_no=78, factory_delivery_state="sent", factory_delivery_required=True,
                       factory_delivery_message_id="sent78", product_name="测试柜", line_status="paid")
    db_session.add_all([o, line])
    db_session.commit()
    return o


def report(addr=NEW, name="更新", phone="13800000002-1234"):
    return workbook(values=[NO, "买家已付款", "测试柜", "原规格", name, addr, phone])


def load(db, raw, at=AT, source="agent_download"):
    result = importer.import_taobao_orders(db, "shipping.xlsx", raw,
                                          source_observed_at=at, source_kind=source)
    assert not result.errors
    db.expire_all()
    return result


def test_complete_address_change_is_atomic_and_audited(db_session, existing):
    db = db_session
    before = batch.preview(db, NO, "中通快运", "10000000001")
    raw = report()
    load(db, raw)
    load(db, raw, AT + timedelta(minutes=1))
    load(db, report(OLD), AT - timedelta(minutes=1))
    assert (existing.customer_name, existing.customer_phone, existing.customer_address) == (
        "更新", "13800000002-1234", NEW)
    assert existing.platform_field_state["recipient"]["changed"]
    assert len(list(db.scalars(select(FieldChange)))) == 3
    assert existing.qty == 1 and existing.status == "paid"
    assert db.scalar(select(OrderDetail)).factory_delivery_message_id == "sent78"
    assert before["snapshot_sha256"] != batch.preview(db, NO, "中通快运", "10000000001")["snapshot_sha256"]


@pytest.mark.parametrize("at,source", [(AT, None), (None, "agent_download"),
                                       (AT - timedelta(days=3), "agent_download"),
                                       (AT + timedelta(days=3), "agent_download")])
def test_unverified_report_cannot_replace(db_session, existing, at, source):
    load(db_session, report(), at, source)
    assert existing.customer_address == OLD and existing.customer_name == "初始"


def test_masked_master_blocks_until_full_shipping(db_session, existing):
    db = db_session
    masked = workbook(["订单编号", "订单状态", "收货地址", "宝贝总数量", "订单创建时间",
                       "买家实付金额", "商品标题", "店铺名称"],
                      [NO, "买家已付款", "海南省 海口市 美兰区 ********", 1,
                       "2026-12-01", 100, "测试柜", "测试店"])
    load(db, masked)
    assert recipient_pending(existing) and existing.customer_address == OLD
    assert not archive._addr_ok_for_factory(existing)
    assert OLD not in factory_sheet.build(db, existing.id).customer_address
    with pytest.raises(batch.ShippingGate, match="收件"):
        batch.preview(db, NO, "中通快运", "10000000001")
    with pytest.raises(ValueError, match="旧址"):
        shipping_label_service.print_label(db, order_id=existing.id)
    row = {"订单提醒": "拍照"}
    fd._recipient_projection(row, existing, None)
    assert "禁止" in row["客户地址"] and "拍照" in row["订单提醒"]
    load(db, report(OLD), AT - timedelta(seconds=2))
    assert recipient_pending(existing)
    load(db, report(), AT + timedelta(seconds=2))
    assert not recipient_pending(existing) and existing.customer_address == NEW


def test_human_recipient_preserved(db_session, existing):
    field_change_service.diff_and_apply(db_session, existing, {"customer_name": "人工"},
                                        table="orders", pk=NO, source="web")
    db_session.commit()
    load(db_session, report())
    assert existing.customer_name == "人工" and existing.customer_address == OLD
    assert recipient_pending(existing)


@pytest.mark.parametrize("multi", [True, False])
def test_conflicting_repeated_rows_are_held(db_session, existing, multi):
    book = load_workbook(BytesIO(report()))
    sheet = book.active
    sheet.append([NO, "买家已付款", "柜", "规格", "另一个", OLD, "13800000003"])
    if multi:
        sheet.title = "发货报表"
        book.create_sheet("销售明细").append(["主订单编号", "子订单编号"])
    buf = BytesIO()
    book.save(buf)
    load(db_session, buf.getvalue())
    assert existing.customer_address == OLD and recipient_pending(existing)


def test_combined_file_shipping_only_row_commits_without_name_change(db_session, existing):
    book = load_workbook(BytesIO(report(name="初始")))
    book.active.title = "发货报表"
    book.create_sheet("销售明细").append(["主订单编号", "子订单编号"])
    buf = BytesIO()
    book.save(buf)
    load(db_session, buf.getvalue())
    assert existing.customer_address == NEW and existing.customer_name == "初始"


def test_table_correction_keeps_worker_attachments_and_never_replays(db_session, existing, monkeypatch):
    load(db_session, report())
    row = {"工厂下单号": "畔色78单"}
    fd._recipient_projection(row, existing, {"archive_id": 1, "name": "old.jpg",
                                            "signature": "factory-sheet:original"})
    prior = {"工厂下单图": [{"file_token": "one", "name": "old.jpg"},
                           {"file_token": "manual", "name": "other.jpg"}]}
    monkeypatch.setattr(fd, "_recipient_print", lambda *a: b"corrected")
    uploads = []
    monkeypatch.setattr(fd.feishu_client, "upload_bitable_image",
                        lambda *a: uploads.append(a[-1]) or "new")
    first = fd._recipient_attachments(db_session, "app", row, prior, {}, "factory-sheet:original")
    assert first == [{"file_token": "new"}, {"file_token": "manual"}]
    first[0]["name"] = row["_sheet_name"]
    second = fd._recipient_attachments(db_session, "app", row, {"工厂下单图": first}, {}, row["_sheet_signature"])
    assert len(uploads) == 1 and [v["file_token"] for v in second] == ["new", "manual"]


def test_store_alias_same_as_production_and_conflicting_store(db_session, existing):
    existing.shop = "畔色店"
    db_session.commit()
    p = importer._OrderRow(NO, customer_name="更新", customer_phone="13800000002",
                          customer_address=NEW, shop="其他店", shipping_source=True,
                          source_kind="agent_download", source_sha256="a", source_observed_at=AT)
    importer._apply_recipient(db_session, existing, p, importer.TaobaoImportReport(), set())
    assert existing.customer_address == OLD and recipient_pending(existing)
    p.shop = "畔色木作"
    p.source_observed_at += timedelta(seconds=1)
    p.source_sha256 = "b"
    importer._apply_recipient(db_session, existing, p, importer.TaobaoImportReport(), set())
    assert existing.customer_address == NEW and not recipient_pending(existing)


def test_repeated_administrative_component_does_not_trigger_false_move():
    assert not importer._different_destination(
        "广东省 测试市 测试区 甲乙街道测试路20号", "广东省 测试市 测试区 甲乙街道 甲乙街道测试路****")


def test_old_flying_order_image_cannot_release_shipment(db_session):
    from tests.test_fulfillment_intake_deadlines import setup
    from app.services import fulfillment_intake
    import hashlib
    order, _ = setup(db_session)
    order.platform_field_state = {"recipient": {"state": "verified", "changed": True}}
    db_session.commit()
    row = SimpleNamespace(image_hash=hashlib.sha256(b"original").hexdigest())
    with pytest.raises(fulfillment_intake.ShippingGate, match="旧图"):
        fulfillment_intake._match(db_session, row)


def test_incomplete_new_contact_does_not_mix_with_old(db_session, existing):
    load(db_session, report(phone="138****5678"))
    assert recipient_pending(existing)
    assert existing.customer_address == OLD and existing.customer_name == "初始"
