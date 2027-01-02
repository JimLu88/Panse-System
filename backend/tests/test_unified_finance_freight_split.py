from copy import deepcopy

import pytest

from app.services import unified_finance_calculation_center as center
from app.services import unified_finance_parameters as params
from app.services import unified_finance_settlement_evidence as evidence
from app.services.unified_finance_hash import canonical_digest
from app.services.unified_finance_source import _Normalizer
from tests.test_unified_finance_formula_extensions import calculation


def scope(n, receipt, flow):
    facts = [dict(payment=evidence.freight_split_key(receipt, flow),
                  documents=[*receipt["proof"]["source_hashes"].values(), receipt["proof"]["phone_sha"]])]
    proof = dict(facts=facts, digest=params.cost.digest(facts))
    rows = [dict(规则="房租年额（元）", 类型=params.MONEY, 设置="40000", 生效值=4000000, 处理说明="年租")]
    spec = dict(shape=params.shape(rows))
    switch = dict(params.plan_freight_splits(rows, spec, proof)["append"], 生效值=1)
    plan = params.plan_freight_splits(rows + [switch], spec, proof)["verified_spec"]
    n.master = params.freight_scope({params.FREIGHT_SPLIT: switch}, plan)
    return switch, plan


def packet():
    n = _Normalizer.__new__(_Normalizer)
    date, tx = "2026-11-01", "20261101" + "4"*20
    flow = dict(id=12, account="主力号", transaction_no=tx, transaction_time=date, amount="-64.30",
                counterparty="承运商", reconciliation_status="open", reconciliation_type="logistics")
    event = dict(id="alipay:12", account_id="account:主力号", transaction_no=tx, source_category="logistics",
                 date=date, amount_cents=-6430, kind="unclassified", source_id="alipay_flows:12")
    months = ["2026-07", "2026-08"]
    proof = dict(flow_id=12, payment_date=date, amount_cents=6430, bank_refs=[3], carrier="承运商",
                 owner_confirmed_months=months, posted=False, order_allocation_confirmed=False,
                 phone_sha="f"*64, source_hashes={"1":"a"*64, "2":"b"*64, "3":"c"*64},
                 statement_lines=[dict(archive=1, cell="M30", month=months[0], amount_cents=3220),
                                  dict(archive=2, cell="M22", month=months[1], amount_cents=3210)])
    receipt = dict(alert_id=1, proof=proof, phone_row="d"*64, transaction=canonical_digest(tx))
    n.source = dict(verified_freight_splits=[receipt], cash_direction_evidence=dict(
        documents={"f"*64:dict(verified_original=True)}))
    n.components_by_id = {}
    n.as_of = date
    n.tables = dict(alipay_flows=[flow], after_sales_payment_links=[], packing_payment_allocations=[],
        daily_operations=[], part_purchases=[], order_settlements=[], prepay_ledgers=[], factory_settlement_payments=[],
        logistics_bills=[dict(carrier="承运商", bill_date=m+"-02") for m in months],
        imported_files=[dict(id=int(k), file_hash=v, kind="alipay" if k=="3" else "logistics")
                        for k,v in proof["source_hashes"].items()])
    n.cash_by_id = {event["id"]:event}
    n.claimed_expense_flows, n.budget_cash_ids = set(), set()
    n.n = dict(payments=[], period_expense_candidates=[], gaps=[])
    switch, plan = scope(n, receipt, flow)
    return n, receipt, flow, switch, plan


def test_split_formula_uses_two_receipts_without_posting_order_costs():
    n, *_ = packet()
    for _ in range(2):
        evidence.clear_freight_splits(n)
    row, = n.n["period_expense_candidates"]
    assert not row["order_allocation_confirmed"] and not n.n["payments"]
    assert [g["code"] for g in n.n["gaps"]] == ["settlement_order_allocation_pending"]
    calc = calculation()
    result = dict(formula_rows=[], datasets={}, formula_inputs=dict(cash_events=list(n.cash_by_id.values())))
    rows = center.build_rows(calc, result, dict(normalized=n.n))
    assert [r["账单核销分"] for r in rows["foundation_12"]] == [3220,3210]
    assert [r["内容/订单"][:7] for r in rows["foundation_12"]] == ["2026-07","2026-08"]
    original, = rows["foundation_25"]
    assert original["待核金额分"] == 6430 and original["付款月份"] == "2026-11"
    check, = center.expected_values(calc,result)["foundation_25"].values()
    assert check["复核余款分"] == 0
    with pytest.raises(ValueError, match="缺少跨月"):
        center.build_rows(calc,result)
    row["evidence"][0]["amount_cents"] -= 1
    with pytest.raises(ValueError, match="核销行"):
        center.build_rows(calc,result,dict(normalized=n.n))


@pytest.mark.parametrize("case", ["changed", "partial", "refund", "reuse", "doc", "merchant", "missing",
                                  "paid", "held", "phone", "date", "months", "flow_id", "inactive", "cutoff"])
def test_ambiguous_freight_stays_open(case):
    n, review, flow, sw, spec = packet()
    t, p = n.tables, review["proof"]
    if case == "changed": p["statement_lines"][0]["cell"]="M31"
    if case == "partial":
        p["statement_lines"][1]["amount_cents"] -= 1
        scope(n,review,flow)
    if case == "refund": t["alipay_flows"].append(dict(flow, id=21, transaction_no=flow["transaction_no"]+"_R"))
    if case == "reuse": n.source["verified_freight_splits"].append(deepcopy(review))
    if case == "doc": t["imported_files"][0]["file_hash"]="e"*64
    if case == "merchant": flow["counterparty"]="不同商家"
    if case == "missing": t["logistics_bills"].pop()
    if case == "paid": t["part_purchases"].append(dict(alipay_flow_no=flow["transaction_no"]))
    if case == "held": n.n["payments"].append(dict(cash_event_id="alipay:12"))
    if case == "phone": n.source["cash_direction_evidence"]={}
    if case == "date": flow["transaction_time"]="2026-10-31"
    if case == "months": p["owner_confirmed_months"].reverse()
    if case == "flow_id": t["supplier_bill_payments"]=[dict(flow_id=12)]
    if case == "inactive":
        with pytest.raises(ValueError):
            params.freight_scope({params.FREIGHT_SPLIT:dict(sw, 生效值=0)},spec)
        n.master=params.freight_scope({params.FREIGHT_SPLIT:dict(sw, 设置="暂停", 生效值=0)},spec)
    if case == "cutoff": n.as_of="2026-10-31"
    evidence.clear_freight_splits(n)
    assert not n.n["period_expense_candidates"] and "freight_split" not in n.cash_by_id["alipay:12"]
