"""Imported header quantities must not become duplicate accessory weights."""
from copy import deepcopy
import pytest
from app.services import unified_finance_monthly_bills as bill


def case():
    return dict(year=2026, as_of="2026-12-30", tables=dict(
        orders=[dict(order_no="M", sku_code="A", qty=1, paid_amount="1749.40", refund_amount="0"),
                dict(order_no="S", sku_code="B", qty=2)],
        pricing_sku_costs=[dict(sku_code="A", mini_handle=0), dict(sku_code="B", mini_handle="15")],
        order_details=[dict(source="import", order_no="M", sub_order_no="M", qty=1, amount="1749.40"),
            dict(source="import", order_no="M", sub_order_no="C1", line_status="signed", qty=1, sku_code="A", amount="1047.96"),
            dict(source="import", order_no="M", sub_order_no="C2", line_status="signed", qty=1, sku_code="B", amount="701.44")],
        alipay_flows=[dict(id=1,amount="-44.95",remark="9-11月五金",transaction_time="2026-12-03")]),
        normalized=dict(orders=[dict(id=k, month="2026-11")for k in "MS"],payments=[],budgets=[],allocations=[],gaps=[],
           components=[dict(id=f"order:{k}:parts",order_id=k,estimate_cents=40500,quantity=1,actuals=[],month="2026-11")for k in "MS"],
           cash_events=[dict(id="alipay:1",amount_cents=-4495,date="2026-12-03")]))


def test_use_real_children_only():
    s=case()
    before=deepcopy(s["tables"])
    rows=bill.apply_monthly_supplier_bills(s)
    assert [(r["order_id"],r["weight"],r["allocated_cents"])for r in rows]==[("M",1500,1498),("S",3000,2997)]
    assert s["tables"]==before and not s["normalized"]["gaps"]
    assert sum(r["amount_cents"]for r in s["normalized"]["allocations"])==4495


@pytest.mark.parametrize("bad", [dict(qty=0),dict(qty=None),dict(qty="1.5"),dict(sub_order_no="C1"),
    dict(sub_order_no=""),dict(sku_code="X"),dict(line_status="cancelled"),dict(refund_status="退款成功"),
    dict(refund_amount="0.01"),dict(amount="701.43")])
def test_malformed_split_does_not_inherit_header(bad):
    s=case()
    s["tables"]["orders"][0]["sku_code"]="B"
    s["tables"]["order_details"][2].update(bad)
    rows=bill.apply_monthly_supplier_bills(s)
    assert [r["order_id"]for r in rows]==["S"]
    assert [g["code"]for g in s["normalized"]["gaps"]]==["monthly_weight_unproven"]


def test_unpriced_header_custom_quantity_does_not_use_entire_estimate():
    s=case()
    s["tables"]["orders"][0].update(qty=16,sku_code="unpriced")
    s["tables"]["order_details"]=[dict(source="import", order_no="M", sub_order_no="M",
        line_status="signed", qty=16, sku_code="B", amount="10699")]
    s["normalized"]["components"][0]["estimate_cents"]=199721
    rows=bill.apply_monthly_supplier_bills(s)
    assert len(rows)==1 and rows[0]["order_id"]=="S"
    assert s["normalized"]["components"][0]["actuals"]==[]
    assert s["normalized"]["gaps"][0]["blocking"]


def test_partial_estimate_cannot_be_silently_capped():
    s=case()
    s["normalized"]["components"][0]["estimate_cents"]=1499
    rows=bill.apply_monthly_supplier_bills(s)
    assert len(rows)==1 and rows[0]["order_id"]=="S"
    assert not s["normalized"]["components"][0]["actuals"]


def test_refund_status_checked_even_when_header_different():
    s=case()
    s["tables"]["order_details"][2].update(line_status="cancelled", refund_status="退款成功")
    assert [r["order_id"] for r in bill.apply_monthly_supplier_bills(s)]==["S"]
