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

def test_new_year_keeps_prior_bills_and_original_coverage():
    s = case()
    previous = deepcopy(s)
    expected = bill.apply_monthly_supplier_bills(previous)
    s.update(year=2027, as_of="2027-01-01", scope={"financial_history_start_year":2026})
    assert bill.apply_monthly_supplier_bills(s) == expected
    assert s["normalized"] == previous["normalized"]


@pytest.mark.parametrize("amount", [29999,30000,30001])
def test_historical_and_current_slices_share_one_payment(amount):
    s = case()
    s.update(year=2027, as_of="2027-02-28", scope={"financial_history_start_year":2026})
    for k in ("orders","components"):
        s["normalized"][k][0]["month"] = "2026-12"
        s["normalized"][k][1]["month"] = "2027-02"
    s["tables"]["alipay_flows"][0].update(remark="2026年12-2月五金",amount=str(-amount/100))
    s["normalized"]["cash_events"][0]["amount_cents"] = -amount
    rows=bill.apply_monthly_supplier_bills(s)
    first=(amount+1)//3
    assert [(r["period_start"],r["period_stop"],r["allocated_cents"])for r in rows]==[(0,1,first),(1,3,amount-first)]
    assert len(s["normalized"]["payments"])==1
    assert sum(r["amount_cents"]for r in s["normalized"]["allocations"])==amount
    assert not s["normalized"].get("period_expense_candidates")


def test_history_missing_basis_does_not_move_entire_payment_to_current_month():
    s = case()
    s.update(year=2027, as_of="2027-02-28", scope={"financial_history_start_year":2026})
    s["tables"]["alipay_flows"][0]["remark"]="2026年12-2月五金"
    for k in ("orders","components"):
        s["normalized"][k][1]["month"]="2027-01"
    assert not bill.apply_monthly_supplier_bills(s)
    assert not s["normalized"]["allocations"]
    assert s["normalized"]["gaps"][-1]["blocking"]


def test_advance_is_not_a_historical_cash_clearing():
    s = case()
    s["tables"]["alipay_flows"][0]["remark"]="2026年11-2月五金"
    rows=bill.apply_monthly_supplier_bills(s)
    assert sum(r["allocated_cents"] for r in rows)==2248
    assert sum(r["amount_cents"] for r in s["normalized"]["allocations"])==2248
    assert not s["normalized"].get("period_expense_candidates")


def test_missing_new_year_weights_preserves_completed_prior_year_slice():
    s = case()
    s["tables"]["alipay_flows"][0]["remark"] = "2026年11-2月五金"
    base = deepcopy(s)
    expected = bill.apply_monthly_supplier_bills(base)
    s.update(year=2027, as_of="2027-02-28", scope={"financial_history_start_year": 2026})
    assert expected and bill.apply_monthly_supplier_bills(s) == expected
    assert s["normalized"]["allocations"] == base["normalized"]["allocations"]
    assert s["normalized"]["gaps"][-1]["month"] == "2027-01"
    assert s["normalized"]["gaps"][-1]["blocking"]


@pytest.mark.parametrize("paid", [1, 2999, 3000, 3001, 8999, 9000])
def test_split_payment_only_settles_paid_amount_not_bill_total(paid):
    s = case()
    s.update(year=2027, as_of="2027-02-28", scope={"financial_history_start_year": 2026})
    for key in ("orders", "components"):
        s["normalized"][key][0]["month"] = "2026-12"
        s["normalized"][key][1]["month"] = "2027-02"
    s["tables"]["alipay_flows"] = []
    s["normalized"]["cash_events"] = []
    payments = []
    for i, cents in enumerate((min(paid, 2000), max(0, paid-2000)), 1):
        if cents:
            payments.append(dict(flow_id=i, amount=f"{cents/100:.2f}"))
            s["normalized"]["cash_events"].append(dict(
                id=f"alipay:{i}", amount_cents=-cents, date="2027-02-27"))
    s["supplier_monthly_bill_evidence"] = [dict(bill_id=75, cost_component="hardware",
        expense_from="2026-12", expense_to="2027-02", total_amount="90", payments=payments)]
    rows = bill.apply_monthly_supplier_bills(s)
    assert [r["allocated_cents"] for r in rows] == [3000, 6000]
    allocations = s["normalized"]["allocations"]
    assert len({a["id"] for a in allocations}) == len(allocations)
    assert sum(a["amount_cents"] for a in allocations) == paid
    assert sum(a["amount_cents"] for a in allocations if a["component_id"] == "order:M:parts") == min(3000, paid)
    for p in payments:
        assert sum(a["amount_cents"] for a in allocations
                   if a["payment_id"] == "payment:alipay:" + str(p["flow_id"])) == bill.money_cents(p["amount"])

    assert [r["payment_allocated_cents"] for r in rows] == [min(paid, 3000), max(0, paid-3000)]
    from types import SimpleNamespace
    from app.services.unified_finance_purchase_formulas import build_rows
    calc = SimpleNamespace(base_row=lambda x: {"记录编号": x["id"]})
    rendered = build_rows(calc, {"datasets": {"purchase_cost_allocations": rows}})["calculation_11"]
    assert len({r["采购行编号"] for r in rendered}) == 2
    assert len({r["采购单号"] for r in rendered}) == 1
    assert [r["已核销"] for r in rendered] == [int(paid >= 3000), int(paid == 9000)]
    if paid < 3000:
        assert "部分付款" in rendered[0]["处理结果"]
        assert "未核销付款" in rendered[1]["处理结果"]
    for row in calc._unified_purchase_expected["calculation_11"].values():
        assert row["尾差份数"] == row["尾差顺位"] == 0
