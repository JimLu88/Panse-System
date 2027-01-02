from copy import deepcopy

import pytest

from app.services import unified_finance_bridge as bridge
from app.services.unified_finance_period_control import digest
from app.services.unified_finance_engine import calculate
from app.services.unified_finance_source import build_snapshot
from app.services import unified_finance_parameters as mp
from tests.test_unified_finance_wallet_refunds import assigned_packet


def mobile_packet(status="open", setting="启用", amount=3000):
    src = assigned_packet(amount)
    src["account_control_evidence"]["documents"] = []
    debit, credit = src["tables"]["alipay_flows"]
    merchant = "P"+"1"*28
    debit.update(related_order_no=merchant, remark=merchant)
    credit.update(related_order_no=merchant, remark="退款-"+merchant, reconciliation_status=status)
    for r in src["normalized"]["cash_events"]:
        r["related_order_id"] = merchant
    doc = "e"*64
    src["cash_direction_evidence"] = {"documents":{doc:{"verified_original":True}}}
    facts = [dict(payment=bridge.phone_refund_key(debit,credit), documents=[doc], lines=[101,99])]
    bundle = dict(facts=facts, digest=mp.cost.digest(facts))
    rows = [dict(规则="取消状态", 类型=mp.TEXT, 设置="关闭", 生效值=2, 处理说明="测试")]
    spec = dict(shape=mp.shape(rows))
    add = mp.plan_phone_refunds(rows,spec,bundle)["append"]
    rule = dict(add, 设置=setting, 生效值=int(setting=="启用"))
    spec = mp.plan_phone_refunds(rows+[rule],spec,bundle)["verified_spec"]
    src["normalized"]["master_controls"] = mp.phone_refund_scope({mp.PHONE_REFUND:rule},spec)
    return src,rule,spec


@pytest.mark.parametrize("status", ["open","matched"])
def test_mobile_receipt_needs_exact_lines_and_formula(status):
    from tests.test_unified_finance_formula_extensions import calculation
    from app.services.unified_finance_calculation_center import build_rows, expected_values
    src,_,_ = mobile_packet(status)
    original = deepcopy(src)
    result = calculate(src)
    assert src == original
    debit,credit = result["datasets"]["cash_treatment"]
    assert not debit["needs_review"] and debit["cleared_cents"] == 3000
    assert credit["category"] == "收到退款" and not result["datasets"]["components"]
    calc = calculation()
    row, = build_rows(calc,result,src)["foundation_25"]
    assert row["原流水关联"] == "alipay:1" and row["退款流水关联"] == "alipay:2"
    assert expected_values(calc,result)["foundation_25"][row["记录编号"]]["复核余款分"] == 0
    bridge.link_statement_refunds(src)
    bridge.link_statement_refunds(src)
    pay, = src["normalized"]["payments"]
    assert pay["statement_refund"]["phone_lines"] == [101,99]


@pytest.mark.parametrize("bad",["off","partial","user","doc","sha","drift","existing","other",
                                "time","gap","copy","merchant","debit","sub","credit","raw","alloc","budget"])
def test_mobile_wallet_block_conflicts(bad):
    src,_,_ = mobile_packet(setting="暂停" if bad=="off" else "启用",amount=2500 if bad=="partial" else 3000)
    n = src["normalized"]
    t = src["tables"]
    a,b = t["alipay_flows"]
    if bad=="user": b["reconciliation_status"]="manual"
    if bad=="doc":
        doc = assigned_packet()["account_control_evidence"]["documents"][0]
        doc["rows"] = doc["rows"][:1]
        doc.pop("evidence_hash")
        src["account_control_evidence"]["documents"] = [dict(doc,evidence_hash=digest(doc))]
    if bad=="sha": src["cash_direction_evidence"]["documents"].clear()
    if bad=="drift": b["counterparty"]="changed"
    if bad=="existing": t["after_sales_payment_links"]=[{"alipay_flow_id":2}]
    if bad=="other": t["prepay_ledgers"]=[{"pay_no":a["transaction_no"]}]
    if bad=="time": a["transaction_time"]=b["transaction_time"]
    if bad=="gap": n["gaps"].clear()
    if bad=="copy": t["alipay_flows"].append(dict(b,id=3))
    if bad=="merchant": t["orders"]=[dict(order_no=a["related_order_no"])]
    if bad=="debit": a["reconciliation_status"]="matched"
    if bad=="sub": t["order_details"]=[dict(sub_order_no=b["related_order_no"])]
    if bad=="credit": n["cash_events"][1]["source_id"]="other"
    if bad=="raw": t["daily_operations"]=[{"alipay_flow_no":b["transaction_no"]}]
    if bad=="alloc": n["allocations"].append(dict(payment_id="payment:alipay:2"))
    if bad=="budget": n["budgets"].append(dict(refund_cash_event_ids=["alipay:2"]))
    bridge.link_statement_refunds(src)
    assert not n["payments"] and len(n["period_expense_candidates"])==1


def test_mobile_receipts_reject_invalid_or_duplicate_lines():
    src,rule,spec = mobile_packet()
    with pytest.raises(ValueError):
        mp.phone_refund_scope({},spec)
    with pytest.raises(ValueError):
        mp.phone_refund_scope({mp.PHONE_REFUND:dict(rule,生效值=0)},spec)
    src["normalized"]["master_controls"]["phone_refund_digest"]="x"
    with pytest.raises(ValueError):
        bridge.link_statement_refunds(src)
    proof=spec["phone_refund_documents"]
    proof["facts"][0]["lines"]=[99,99]
    proof["digest"]=mp.cost.digest(proof["facts"])
    with pytest.raises(ValueError):
        mp.phone_refund_scope({mp.PHONE_REFUND:rule},spec)
