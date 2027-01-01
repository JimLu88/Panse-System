"""Supplier scope only changes the unallocated payment category."""
from copy import deepcopy

import pytest

from app.services import unified_finance_parameters as mp
from app.services.unified_finance_source import _Normalizer
from tests.test_unified_finance_source import make_source, flow

PARTY = "甲板材(**甲)"


def source():
    a = flow(id=10, transaction_no="T10", counterparty=PARTY, reconciliation_type="boguan_payment")
    b = flow(id=20, transaction_no="T20", counterparty=PARTY, remark="名单", amount="-440")
    p = dict(id=1, alipay_flow_no="T10", supplier=PARTY, amount="80", payment_status="paid",
             payment_date="2026-05-01", purchase_type="岩板纸单逐单已付", related_order_no="O1")
    q = dict(p, id=2, amount="20", purchase_type="岩板纸单待分配", related_order_no=None)
    return make_source(alipay_flows=[a, b], part_purchases=[p, q])


def proof():
    from app.services.unified_finance_classification import slab_payment_key
    flow = source()["tables"]["alipay_flows"][1]
    key = slab_payment_key(flow, dict(date="2026-05-01", amount_cents=-44000))
    facts = [dict(payment=key, documents=["a"*64])]
    return {"facts":facts, "digest":mp.cost.digest(facts)}


def classify(raw, names=(PARTY,)):
    orig = deepcopy(raw)
    n = _Normalizer(raw, "2026-06-30", 2026)
    n.master = dict(slab_payees=names, **mp.slab_scope({"slab_documents": proof()})) if names else None
    n.normalize_cash()
    n.normalize_flow_expenses()
    assert orig == raw
    return n.n


def candidate(n):
    row, = [c for c in n["period_expense_candidates"] if c["cash_event_id"] == "alipay:20"]
    return row


def test_parameter_changes_only_routing_not_cost_cash_or_coverage():
    a, b = classify(source()), classify(source(), ())
    assert candidate(a)["category"] == "配件"
    assert candidate(b)["category"] == "供应商付款待核"
    assert candidate(a)["amount_cents"] == 44000
    assert candidate(a)["deduplication_confirmed"] is False
    assert any(g["code"] == "expense_allocation_required" and g["blocking"] for g in a["gaps"])
    candidate(a)["category"] = candidate(b)["category"]
    assert a == b and not a["components"] and not a["allocations"]


@pytest.mark.parametrize("edit", [
    {"supplier":"另一家"}, {"payment_date":"2026-05-02"}, {"payment_status":"pending"},
    {"amount":"79.99"}, {"amount":None}, {"id":2}, {"related_order_no":None},
    {"purchase_type":"未确认"}, {"alipay_flow_no":"other"}])
def test_unproved_party_does_not_claim_a_parts_payment(edit):
    raw=source()
    raw["tables"]["part_purchases"][0].update(edit)
    assert candidate(classify(raw))["category"] == "供应商付款待核"


@pytest.mark.parametrize("edit", [{"remark":"另一笔"}, {"transaction_no":"T10"}])
def test_account_or_transaction_conflict(edit):
    raw=source()
    raw["tables"]["alipay_flows"][1].update(edit)
    assert candidate(classify(raw))["category"] == "供应商付款待核"


@pytest.mark.parametrize("text,kind", [("打包结账","打包"), ("柜玻璃","配件"), ("顺丰速运","物流"), ("安装费","安装")])
def test_explicit_use_wins(text,kind):
    raw=source()
    raw["tables"]["alipay_flows"][1]["remark"]=text
    assert candidate(classify(raw))["category"] == kind


def test_nonmatching_counterparty_not_assumed_packing():
    raw=source()
    raw["tables"]["alipay_flows"][1]["counterparty"]="和国(不同商家)"
    n = classify(raw)
    assert [c["category"] for c in n["components"]] == ["待核杂费"]
    assert not any(c["cash_event_id"] == "alipay:20" for c in n["period_expense_candidates"])


def test_parameter_resume_and_exact_shape():
    rows=[{"规则":"取消状态", "类型":mp.TEXT, "设置":"关闭", "生效值":2, "处理说明":"test"}]
    spec={"shape":mp.shape(rows)}
    pending = mp.plan_slab_payees(rows,spec,[PARTY],proof())
    assert pending["verified_spec"] is None
    row = {**pending["append"], "生效值":len(PARTY)}
    result = mp.plan_slab_payees(rows+[row],spec,[PARTY],proof())
    assert result["append"] is None and result["verified_spec"]["shape"] == mp.shape(rows+[row])
    for bad in [rows+[row,row],rows+[dict(row,生效值=0)],rows+[dict(row,处理说明="改")],rows+[dict(row,设置="*")]]:
        with pytest.raises(ValueError):
            mp.plan_slab_payees(bad,spec,[PARTY],proof())

def test_same_name_on_other_account_cannot_waive_expense():
    raw=source()
    raw["tables"]["alipay_flows"][1]["account"]="个人号"
    assert [r["category"] for r in classify(raw)["components"]] == ["待核杂费"]


def test_changed_proof_rejected_even_when_shape_matches():
    data=proof()
    data["facts"][0]["documents"]=["b"*64]
    with pytest.raises(ValueError):
        mp.slab_scope({"slab_documents":data})
    data["facts"]*=2
    data["digest"]=mp.cost.digest(data["facts"])
    with pytest.raises(ValueError):
        mp.slab_scope({"slab_documents":data})
