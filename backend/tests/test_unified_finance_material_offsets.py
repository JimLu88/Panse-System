from copy import deepcopy

import pytest

from app.services import unified_finance_calculation_center as center
from app.services import unified_finance_parameters as params
from app.services import unified_finance_settlement_evidence as evidence
from app.services.unified_finance_source import _Normalizer
from tests.test_unified_finance_formula_extensions import calculation


def packet(imported=False):
    day, tx, eid = "2026-08-12", "20260812" + "1"*20, "alipay:17"
    flow = dict(id=17, account="主力号", transaction_no=tx, amount="-330", counterparty="木材厂",
                reconciliation_status="open")
    buy = dict(id=2, purchase_no="P2", material_name="0812榉木采购", payment_method="支付宝",
               purchase_date=day, payment_date=day, amount="330", total_amount="330", freight=None,
               alipay_flow_no=tx, payment_status="paid")
    data = dict(flow_id=17, purchase_id=2, line=11, amount_cents=33000, statement="c"*64, date=day,
                documents=[c*64 for c in "abcd"])
    t = {k: [] for k in ("part_returns", "factory_recon_items", "factory_settlement_payments",
        "purchase_cost_links", "purchase_cost_sources", "inventory_lock_ledger", "order_accessory_items",
        "after_sales_payment_links", "order_settlements", "packing_payment_allocations", "prepay_ledgers")}
    t.update(alipay_flows=[flow], part_purchases=[buy])
    if imported:
        data.update(item_id=81, settlement_id=22)
        t["factory_recon_items"].append(dict(id=81, source="import", resolved=False, source_sheet="9月账单",
            source_file_hash=data["statement"], detail="榉木", settle_price="-330"))
        t["factory_settlement_payments"].append(dict(id=22, settlement_month="2026-09", paid_amount="580",
                                                    reversed_at=None))
    else:
        data.update(annual="d"*64, annual_line=401, cells=["G4","G5"], month="2026-09", credits=[21000,12000])
    events = {eid: dict(id=eid, transaction_no=tx, account_id="account:主力号", kind="unclassified",
                        date=day, amount_cents=-33000, source_id="alipay_flows:17")}
    n = _Normalizer.__new__(_Normalizer)
    n.as_of, n.tables, n.cash_by_id = "2026-10-03", t, events
    n.claimed_expense_flows, n.budget_cash_ids, n.components_by_id = set(), set(), {}
    n.n = dict(payments=[], period_expense_candidates=[], gaps=[])
    n.source = dict(verified_material_offsets=[data], cash_direction_evidence=dict(
        documents={"a"*64:dict(verified_original=True)}))
    offset = evidence.material_offsets(t, events, [data], n.as_of)[eid]
    facts = [dict(payment=offset["payment"], documents=data["documents"])]
    proof = dict(facts=facts, digest=params.cost.digest(facts))
    rows = [dict(规则="房租年额（元）",类型=params.MONEY,设置="40000",生效值=4000000,处理说明="年租")]
    spec = dict(shape=params.shape(rows))
    switch = dict(params.plan_material_offsets(rows,spec,proof)["append"], 生效值=1)
    plan = params.plan_material_offsets(rows+[switch],spec,proof)["verified_spec"]
    n.master = params.material_scope({params.MATERIAL_OFFSET:switch},plan)
    return n, data, switch, plan


@pytest.mark.parametrize("imported", [True, False])
def test_unique_credit_only_once_without_order_posting(imported):
    n, data, _, _ = packet(imported)
    for _ in range(2):
        evidence.clear_material_offsets(n)
    line, = n.n["period_expense_candidates"]
    assert line["amount_cents"] == 33000 and not line["order_allocation_confirmed"]
    assert not n.n["payments"] and len(n.n["gaps"]) == 1
    calc = calculation()
    inputs = dict(cash_events=list(n.cash_by_id.values()))
    result = dict(formula_rows=[], datasets={}, formula_inputs=inputs)
    rows = center.build_rows(calc,result,dict(normalized=n.n))
    assert len(rows["foundation_12"]) == (1 if imported else 2)
    assert sum(x["账单核销分"] for x in rows["foundation_12"]) == rows["foundation_25"][0]["待核金额分"] == 33000
    output, = center.expected_values(calc,result)["foundation_25"].values()
    assert output["复核余款分"] == 0
    with pytest.raises(ValueError, match="缺少工厂"):
        center.build_rows(calc,result)
    line["evidence"][0]["amount_cents"] += 1
    with pytest.raises(ValueError, match="抵扣行"):
        center.build_rows(calc,result,dict(normalized=n.n))


def test_formula_must_be_read_back():
    n, _, sw, spec = packet()
    assert params.material_scope({}, {}) == {}
    with pytest.raises(ValueError):
        params.material_scope({}, spec)
    with pytest.raises(ValueError):
        params.material_scope({params.MATERIAL_OFFSET:dict(sw, 生效值=0)}, spec)
    n.master = params.material_scope({params.MATERIAL_OFFSET:dict(sw, 设置="暂停", 生效值=0)}, spec)
    evidence.clear_material_offsets(n)
    assert not n.n["period_expense_candidates"]


@pytest.mark.parametrize("case", ["wrong_account","mirror","changed","no_switch","unverified","stale","taken",
    "split","return","purchase","duplicate","service","reuse","wrong_day","later","refund","linked","missing",
    "no_source","wrong_type","unknown_freight","reversed","changed_bill","resolved","same_cell","new_import"])
def test_incomplete_or_used_material_remains_pending(case):
    n, proof, _, _ = packet(case in ("reversed","changed_bill","resolved"))
    t = n.tables
    event = n.cash_by_id["alipay:17"]
    flow = t["alipay_flows"][0]
    if case == "wrong_account": event["account_id"] = "account:企业号"
    if case == "mirror": event["paired_id"] = "alipay:18"
    if case == "changed": flow["remark"] = "工厂定金"
    if case == "no_switch": n.master = {}
    if case == "unverified": n.source["cash_direction_evidence"] = {}
    if case == "stale": proof["line"] += 1
    if case == "taken": n.claimed_expense_flows.add("alipay:17")
    if case == "split": proof["credits"] = [22000,11000]
    if case == "return": t["part_returns"].append(dict(related_purchase_no="P2"))
    if case == "purchase": t["part_purchases"].append(dict(t["part_purchases"][0], id=3))
    if case == "duplicate": t["alipay_flows"].append(dict(flow,id=18,transaction_no=flow["transaction_no"]+"_1"))
    if case == "service": t["after_sales_payment_links"].append(dict(alipay_flow_id=17))
    if case == "reuse": n.source["verified_material_offsets"].append(deepcopy(proof))
    if case == "wrong_day": event["date"] = "2026-08-13"
    if case == "later": n.as_of = "2026-08-31"
    if case == "refund": t["alipay_flows"].append(dict(flow,id=18,transaction_no="x",amount="1"))
    if case == "linked": t["order_accessory_items"].append(dict(part_purchase_id=2))
    if case == "missing": del t["part_returns"]
    if case == "no_source": del event["source_id"]
    if case == "wrong_type": flow["reconciliation_type"] = "factory_payment"
    if case == "unknown_freight": del t["part_purchases"][0]["freight"]
    if case == "reversed": t["factory_settlement_payments"][0]["reversed_at"] = n.as_of
    if case == "changed_bill": t["factory_recon_items"][0]["settle_price"] = "-220"
    if case == "resolved": t["factory_recon_items"][0]["resolved"] = True
    if case == "same_cell": proof["cells"] = ["G4","G4"]
    if case == "new_import": t["factory_recon_items"].append(dict(id=2,source_file_hash=proof["statement"]))
    evidence.clear_material_offsets(n)
    assert not n.n["period_expense_candidates"] and "material_offset" not in event
