"""销售明细中的交易关闭仅属于该商品，主单状态不能随行序改变。"""
import csv
import io
from decimal import Decimal

import pytest
from openpyxl import Workbook

from app.models.order import Order, OrderDetail
from app.services import taobao_order_import as importer


MASTER = ["订单编号", "订单状态", "买家应付货款", "买家实付金额", "退款金额", "商品属性"]
HEAD = ["子订单编号", "主订单编号", "商品标题", "订单状态", "买家应付货款",
        "买家实付金额", "退款金额", "退款状态"]
SUCCESS = ["P", "交易成功", "2876.75", "20.41", "2856.34", ""]
RETURNED = ["A", "P", "餐桌", "交易关闭", "2856.34", "2856.34", "2856.34", "退款成功"]
SAMPLE = ["B", "P", "木样", "交易成功", "20.41", "20.41", "", "没有申请退款"]


def load(db, *rows, master=False):
    data = io.StringIO()
    csv.writer(data).writerows([MASTER if master else HEAD, *rows])
    rep = importer.import_taobao_orders(db, "export.csv", data.getvalue().encode("gbk"))
    assert not rep.errors and rep.inserted + rep.updated == 1
    return db.query(Order).filter_by(order_no="P").one(), rep


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("sequence", ["MDMD", "DMDM", "DD", "DMMD"])
def test_partial_refund_keeps_real_sale_in_both_orders(db_session, reverse, sequence):
    rows = [RETURNED, SAMPLE]
    for step in sequence:
        if step == "M":
            order, rep = load(db_session, SUCCESS, master=True)
        else:
            order, rep = load(db_session, *(rows[::-1] if reverse else rows))
            reverse = not reverse
        assert order.status == "signed" and not rep.status_changed
        assert order.paid_amount - (order.refund_amount or 0) == Decimal("20.41")
    children = db_session.query(OrderDetail).filter(OrderDetail.sub_order_no.in_(["A", "B"])).all()
    assert {r.sub_order_no: r.line_status for r in children} == {"A": "cancelled", "B": "signed"}


@pytest.mark.parametrize("with_history", [False, True])
def test_single_refunded_child_cannot_cancel_parent(db_session, with_history):
    load(db_session, SUCCESS, master=True)
    if with_history:
        load(db_session, SAMPLE, RETURNED)
    for _ in range(2):
        order, rep = load(db_session, RETURNED)
        assert order.status == "signed" and not rep.status_changed
        assert order.paid_amount == Decimal("20.41") and order.refund_amount == 0


@pytest.mark.parametrize("text, expected", [
    ("买家已付款，等待卖家发货", "paid"), ("卖家已发货，等待买家确认", "shipped")])
@pytest.mark.parametrize("reverse", [False, True])
def test_open_item_not_assumed_signed(db_session, text, expected, reverse):
    live = ["C", "P", "椅子", text, "1", "1", "", ""]
    rows = [RETURNED, SAMPLE, live]
    order, _ = load(db_session, *(rows[::-1] if reverse else rows))
    assert order.status == expected


@pytest.mark.parametrize("reverse", [False, True])
def test_full_refund_and_service_do_not_look_like_sale(db_session, reverse):
    rows = [RETURNED, ["B", "P", "木样", "交易关闭", "20.41", "20.41", "20.41", "退款成功"],
            ["S", "P", "送货入户", "交易成功", "0", "0", "", ""]]
    order, _ = load(db_session, *(rows[::-1] if reverse else rows))
    assert order.status == "cancelled"


def test_master_closure_wins_even_if_details_are_stale(db_session):
    load(db_session, SAMPLE, RETURNED)
    closed = ["P", "交易关闭", "2876.75", "0", "2876.75", ""]
    order, _ = load(db_session, closed, master=True)
    assert order.status == "cancelled"
    order, rep = load(db_session, SAMPLE, RETURNED)
    assert order.status == "cancelled" and not rep.status_changed


@pytest.mark.parametrize("master_status, expected", [("交易关闭", "cancelled"), ("", "signed")])
def test_combined_workbook_respects_explicit_master_only(db_session, master_status, expected):
    book = Workbook()
    sheet = book.active
    sheet.title = "订单报表"
    sheet.append(MASTER)
    sheet.append(["P", master_status, "2876.75", "2876.75", "2856.34", ""])
    details = book.create_sheet("销售明细")
    for row in [HEAD, RETURNED, SAMPLE]:
        details.append(row)
    data = io.BytesIO()
    book.save(data)
    rep = importer.import_taobao_orders(db_session, "export.xlsx", data.getvalue())
    assert rep.inserted == 1
    assert db_session.query(Order).one().status == expected


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("existing", [False, True])
def test_refunded_items_not_revived_by_paid_parent_summary(db_session, reverse, existing):
    if existing:
        load(db_session, ["P", "交易关闭", "2876.75", "0", "2876.75", ""], master=True)
    rows = [["P", "P", "整单汇总", "买家已付款，等待卖家发货", "2876.75", "0", "", ""],
            RETURNED, ["B", "P", "木样", "交易关闭", "20.41", "20.41", "20.41", "退款成功"]]
    for _ in range(2):
        order, rep = load(db_session, *(rows[::-1] if reverse else rows))
        assert order.status == "cancelled" and not rep.status_changed
        reverse = not reverse


def test_known_child_missing_even_when_amount_matches(db_session):
    load(db_session, SAMPLE, RETURNED)
    order, rep = load(db_session, ["A", "P", "餐桌", "交易关闭", "2876.75",
                                    "2876.75", "2876.75", "退款成功"])
    assert order.status == "signed" and not rep.status_changed


def test_all_children_newly_cancelled(db_session):
    load(db_session, SUCCESS, master=True)
    order, rep = load(db_session, RETURNED, ["B", "P", "木样", "交易关闭",
                                             "20.41", "20.41", "20.41", "退款成功"])
    assert order.status == "cancelled" and rep.status_changed == 1


def test_repeated_closed_label_is_not_full_refund_with_one_cent_remaining(db_session):
    order, _ = load(db_session, RETURNED, ["B", "P", "木样", "交易关闭", "0.01", "0.01", "", ""])
    assert order.status == "paid"


def test_same_price_with_separate_sku_is_a_real_item(db_session):
    rows = [HEAD + ["商家编码"], RETURNED + ["A01"],
            ["P", "P", "餐椅", "交易成功", "2856.34", "2856.34", "", "", "B01"]]
    data = io.StringIO()
    csv.writer(data).writerows(rows)
    rep = importer.import_taobao_orders(db_session, "sales.csv", data.getvalue().encode("gbk"))
    assert rep.inserted == 1 and db_session.query(Order).one().status == "signed"


def test_small_price_refund_cannot_cancel_signed_master(db_session):
    load(db_session, ["P", "交易成功", "100", "95", "5", ""], master=True)
    order, rep = load(db_session, ["A", "P", "餐桌", "交易关闭", "100", "100", "5", "退款成功"])
    assert order.status == "signed" and not rep.status_changed
