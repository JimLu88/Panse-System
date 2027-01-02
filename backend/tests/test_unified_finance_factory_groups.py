from copy import deepcopy

import pytest
from app.services import unified_finance_calculation_center as center
from app.services import unified_finance_parameters as params
from app.services import unified_finance_settlement_evidence as evidence
from app.services.unified_finance_source import _Normalizer
from tests.test_unified_finance_formula_extensions import calculation


def setup_group(partial=True, case=None):
    n = _Normalizer.__new__(_Normalizer)
    n.components_by_id = {}
    n.as_of = "2026-12-31"
    n.cash_by_id, n.claimed_expense_flows, n.budget_cash_ids = {}, set(), set()
    n.n = dict(payments=[], period_expense_candidates=[], gaps=[])
    n.source = dict(cash_direction_evidence=dict(documents={"b"*64:dict(verified_original=True)}))
    t = n.tables = dict(alipay_flows=[], factory_reconciliations=[], factory_settlement_payments=[],
        factory_recon_items=[], supplier_bill_payments=[], part_purchases=[], after_sales_payment_links=[],
        packing_payment_allocations=[], daily_operations=[], imported_files=[dict(kind="alipay", file_hash="b"*64)],
        order_settlements=[])
    g = dict(month="2026-08", lines=[], verified=True, statement="a"*64, bank="b"*64,
             total=6500, balance=100, discount=0, cells={"G22":2400, "G23":4000})
    for i, value in enumerate((2400, 2000, 2000), 1):
        day, tx = "2026-09-0"+str(i), "ref"+str(i)
        g["lines"].append(dict(flow=i, date=day, cents=value, bank_line=12+i, cell="G22" if i==1 else "G23", item=i))
        t["alipay_flows"].append(dict(id=i, account="主力号", transaction_no=tx, transaction_time=day,
            amount=str(-value//100), counterparty="工厂", reconciliation_type="factory_payment", reconciliation_status="open"))
        eid = f"alipay:{i}"
        n.cash_by_id[eid] = dict(id=eid, account_id="account:主力号", transaction_no=tx, date=day,
            source_id=f"alipay_flows:{i}", source_category="factory_payment", amount_cents=-value, kind="unclassified")
        t["factory_recon_items"].append(dict(id=i, source_file_hash=g["statement"], settle_price=-value//100))
    if not partial:
        g.update(batch=5, recon=6, balance=0, total=6401, discount=1)
        t["factory_reconciliations"].append(dict(id=6, billing_period="2026年8月结账", status="balanced",
            alipay_flow_no="ref1;ref2;ref3", paid_amount=64, bill_amount="64.01", diff_amount="0.01"))
        t["factory_settlement_payments"].append(dict(id=5, settlement_month=g["month"], paid_amount=64,
            alipay_flow_no="ref3"))
        n.record_settlement_clearing({"alipay:3":[dict(amount_cents=2000, expense_month=g["month"],
            source_id="factory_settlement_payments:5")]})
    if case == "cells": g["cells"]["G23"] -= 1
    if case == "balance": g["balance"] -= 1
    if case == "receipt": g["lines"][1]["bank_line"] = 13
    if case == "split": g["lines"][0]["cents"] += 1
    if case == "reversal": t["factory_settlement_payments"][0]["reversed_at"] = "2026-12-02"
    if case == "ledger": t["factory_reconciliations"][0]["alipay_flow_no"] = "ref1;ref3"
    docs = [g["statement"],g["bank"]]
    facts = [dict(payment=evidence.factory_group_key(t,g,docs),documents=docs,group=g)]
    proof = dict(facts=facts,digest=params.cost.digest(facts))
    base = [dict(规则="房租年额（元）", 类型=params.MONEY, 设置="40000", 生效值=4000000, 处理说明="年租")]
    spec = dict(shape=params.shape(base))
    switch = dict(params.plan_factory_groups(base,spec,proof)["append"],生效值=1)
    if case == "off": switch.update(设置="暂停",生效值=0)
    spec = params.plan_factory_groups(base+[switch],spec,proof)["verified_spec"]
    n.master = params.factory_scope({params.FACTORY_GROUP:switch},spec)
    return n


@pytest.mark.parametrize("partial", [True, False])
def test_installment_group_is_proved_once(partial):
    n = setup_group(partial)
    for _ in range(2):
        evidence.clear_factory_groups(n)
    assert len(n.n["period_expense_candidates"]) == 3 and not n.n["payments"]
    assert sum(r["amount_cents"] for r in n.n["period_expense_candidates"]) == 6400
    calc = calculation()
    result = dict(formula_rows=[], datasets={}, formula_inputs=dict(cash_events=list(n.cash_by_id.values())))
    rows = center.build_rows(calc,result,dict(normalized=n.n))
    assert len(rows["foundation_12"]) == len(rows["foundation_25"]) == (3 if partial else 2)
    assert sum(r["账单核销分"] for r in rows["foundation_12"]) == (6400 if partial else 4400)
    assert all(r["复核余款分"] == 0 for r in center.expected_values(calc,result)["foundation_25"].values())
    with pytest.raises(ValueError,match="缺工厂"):
        center.build_rows(calc,result)
    n.n["period_expense_candidates"][-1]["amount_cents"] += 1
    with pytest.raises(ValueError,match="实付行不符"):
        center.build_rows(calc,result,dict(normalized=n.n))


@pytest.mark.parametrize("case", ["change","paid","refund","conflict","cutoff","supplier","off","receipt",
    "cells","split","balance","missing","new","tamper","ledger","reversal","tail","linked","original","bank"])
def test_skip_whole_group_and_preserve_existing_tail(case):
    n = setup_group(case not in {"ledger","reversal","tail","linked","original"},case)
    t = n.tables
    if case == "change": t["alipay_flows"][0]["remark"]="改绑"
    if case == "paid": n.claimed_expense_flows.add("alipay:1")
    if case == "refund": t["alipay_flows"].append(dict(t["alipay_flows"][0],id=9,transaction_no="ref1_R"))
    if case == "conflict": t["alipay_flows"][0]["wallet_recipient_conflict"]=True
    if case == "cutoff": n.as_of="2026-09-02"
    if case == "supplier": t["supplier_bill_payments"].append(dict(flow_id=2))
    if case == "missing": del t["supplier_bill_payments"]
    if case == "new": t["factory_settlement_payments"].append(dict(id=7,settlement_month="2026-08"))
    if case == "tamper": n.master["factory_group_digest"]="0"*64
    if case == "tail": n.n["period_expense_candidates"][0]["amount_cents"] -= 1
    if case == "linked": t["part_purchases"].append(dict(alipay_flow_no="ref3"))
    if case == "original": t["factory_recon_items"][0]["settle_price"]=-30
    if case == "bank": t["imported_files"].clear()
    before = deepcopy(n.n)
    evidence.clear_factory_groups(n)
    assert n.n == before and not any(v.get("factory_installment")for v in n.cash_by_id.values())
