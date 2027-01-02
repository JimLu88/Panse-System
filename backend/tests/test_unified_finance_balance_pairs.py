from types import SimpleNamespace
import pytest

from app.services import unified_finance_parameters as mp
from app.services.unified_finance_cash_direction import balance_pair_key, link_balance_pairs
from app.services.unified_finance_classification import outflow_audit
from app.services.unified_finance_calculation_center import build_rows, expected_values
from tests.test_unified_finance_formula_extensions import calculation


def sample():
    stamp = "2026-03-20T12:22:30+08:00"
    flows, events, dates = [], {}, {}
    for i, kind, value, balance, suffix in [(1, "支出", -13, "0", "88330"), (2, "收入", 13, "0.13", "88331")]:
        f = dict(id=i, transaction_no=str(12345678901235-i)+suffix, transaction_type=kind,
                 account="爱群号", amount=str(value/100), balance=balance, remark="同笔原件",
                 reconciliation_type="customer_payment")
        flows.append(f)
        dates[i] = dict(sheet="流水", row=i+3, transaction_time=stamp, document_sha256="a"*64,
                        expected_amount_cents=value)
        key = "alipay:"+str(i)
        events[key] = dict(id=key, transaction_no=f["transaction_no"], amount_cents=value, date=stamp[:10],
                           account_id="account:爱群号", source_category="customer_payment", kind="unclassified")
    n = dict(payments=[], receivables=[], period_expense_candidates=[], budgets=[], components=[],
             cash_events=list(events.values()))
    return SimpleNamespace(n=n, tables=dict(alipay_flows=flows), cash_by_id=events,
                           claimed_expense_flows=set(), budget_cash_ids=set(), cash_date_overrides=dates)


def activate(x, enabled=True):
    key = balance_pair_key(*x.tables["alipay_flows"][:2], *list(x.cash_date_overrides.values())[:2])
    facts = [dict(payment=key, documents=["a"*64])]
    proof = dict(facts=facts, digest=mp.cost.digest(facts))
    old = [dict(规则="取消状态", 类型=mp.TEXT, 设置="关闭", 生效值=2, 处理说明="test")]
    spec = dict(shape=mp.shape(old))
    req = mp.plan_balance_pairs(old, spec, proof)
    assert not req["verified_spec"]
    row = dict(req["append"], 设置="启用" if enabled else "暂停", 生效值=int(enabled))
    new = mp.plan_balance_pairs(old+[row], spec, proof)["verified_spec"]
    x.master = mp.balance_pair_scope({mp.BALANCE_PAIR:row}, new)
    return row, new


def test_cash_pair_real_formula_keeps_both_and_checks_no_double_use():
    x = sample()
    activate(x)
    link_balance_pairs(x)
    treatment, totals = outflow_audit(x.n, {"datasets":{}})
    assert treatment[0]["noncost_cents"] == 13 and not treatment[0]["needs_review"]
    assert treatment[0]["evidence_ids"] == ["alipay:2"] and totals[0]["pending_cents"] == 0
    assert [e["amount_cents"] for e in treatment] == [-13,13]
    result = dict(datasets={}, formula_inputs=x.n, formula_rows=[])
    calc = calculation()
    item, = build_rows(calc,result)["foundation_25"]
    assert item["原流水关联"] == "alipay:1" and item["同笔入账关联"] == "alipay:2"
    assert not item["退款流水关联"] and item["待核金额分"] == 13
    assert expected_values(calc,result)["foundation_25"][item["记录编号"]]["复核余款分"] == 0
    expr = calc.formulas["foundation_25:复核余款分"]
    for k,v in [("foundation_25","同笔入账关联"),("calculation_16","流入分"),("calculation_16","流出分")]:
        assert calc.fields[k][v]["field_id"] in expr
    assert ">0" in expr and "-1" in expr
    x.n["cash_events"][1]["amount_cents"] += 1
    with pytest.raises(ValueError):
        outflow_audit(x.n, {"datasets":{}})
    with pytest.raises(ValueError):
        expected_values(calc,result)


@pytest.mark.parametrize("field,value",[
    ("account","其他"),("remark","旁单"),("counterparty","对方"),("transaction_type","转账"),
    ("balance","1"),("platform_order_no","o"),("transaction_no","other"),("reconciliation_type","factory_payment")])
def test_even_new_signature_cannot_override_conflict(field,value):
    x = sample()
    x.tables["alipay_flows"][0][field] = value
    activate(x)
    link_balance_pairs(x)
    assert "balance_pair" not in x.n["cash_events"][0]


@pytest.mark.parametrize("conflict",["off","old","row","stamp","payment","claim","hash","duplicate","after","settle","budget","split","wrong_sign"])
def test_cash_pair_requires_unique_available_original(conflict):
    x = sample()
    activate(x,conflict!="off")
    a,b = x.tables["alipay_flows"]
    if conflict=="old": x.master = None
    if conflict=="row": x.cash_date_overrides[2]["row"] += 1
    if conflict=="stamp": x.cash_date_overrides[1]["transaction_time"] += "0"
    if conflict=="payment": x.n["payments"].append(dict(refund_cash_event_ids=["alipay:2"]))
    if conflict=="claim": x.claimed_expense_flows.add("alipay:1")
    if conflict=="hash": x.master["balance_pair_keys"] = ["f"*64]
    if conflict=="duplicate": x.tables["alipay_flows"].append(dict(b,id=3))
    if conflict=="after": x.tables["after_sales"] = [dict(alipay_flow_no=a["transaction_no"])]
    if conflict=="settle": x.tables["order_settlements"] = [dict(pay_no=b["transaction_no"])]
    if conflict=="budget": x.n["budgets"].append(dict(fund_cash_event_ids=["alipay:1"]))
    if conflict=="split": x.tables["alipay_flows"].append(dict(a,id=3,transaction_no=a["transaction_no"]+"_2"))
    if conflict=="wrong_sign": x.n["cash_events"][0]["amount_cents"] = 13
    link_balance_pairs(x)
    assert "balance_pair" not in x.n["cash_events"][0]
    assert "balance_pair_debit" not in x.n["cash_events"][1]


def test_parameter_tamper_rejected():
    row,spec = activate(sample())
    for changed in [{}, {mp.BALANCE_PAIR:dict(row,生效值=0)}, {mp.BALANCE_PAIR:dict(row,处理说明="全清")}]:
        with pytest.raises(ValueError):
            mp.balance_pair_scope(changed,spec)

def auto_example():
    x = sample()
    a,b = x.tables["alipay_flows"]
    a.update(reconciliation_type="refund_out",related_order_no="5"*28)
    b.update(reconciliation_type="refund_in")
    r = dict(id=17, status="auto", alipay_flow_no=a["transaction_no"], platform_order_no=a["related_order_no"],
             reason=a["remark"], payment_link_managed=False, direct_compensation="0.13",
             remark=f"自动从支付宝流水 {a['transaction_no']} 生成")
    for k in ("compensation_fee", "good_review_refund", "in_platform_total", "second_visit_fee",
              "return_pack_freight", "out_platform_total", "refill_freight", "wanshifu_deduction",
              "factory_compensation", "logistics_compensation"):
        r[k] = None
    x.tables["after_sales"] = [r]
    x.master = {"balance_pair_keys":[balance_pair_key(a,b,*x.cash_date_overrides.values(),r["id"])]}
    return x,r


@pytest.mark.parametrize("conflict",["none","linked","copy","removed","order","detail","amount","status","ref","fee","note","missing","managed"])
def test_only_untouched_orphan_copy_can_be_retained_without_another_cost(conflict):
    from copy import deepcopy
    x,r = auto_example()
    if conflict=="linked": x.tables["after_sales_payment_links"] = [dict(after_sales_id=17)]
    if conflict=="copy": x.tables["after_sales"].append(dict(r,id=18))
    if conflict=="removed": x.tables["after_sales"] = []
    if conflict=="order": x.tables["orders"] = [dict(order_no=r["platform_order_no"])]
    if conflict=="detail": x.tables["order_details"] = [dict(sub_order_no=r["platform_order_no"])]
    if conflict=="amount": r["direct_compensation"] = "0.14"
    if conflict=="status": r["status"] = "confirmed"
    if conflict=="ref": r["platform_order_no"] = "other"
    if conflict=="fee": r["refill_freight"] = "0.02"
    if conflict=="note": r["remark"] = "人工已付"
    if conflict=="missing": del r["compensation_fee"]
    if conflict=="managed": r["payment_link_managed"] = True
    before = deepcopy(x.tables)
    link_balance_pairs(x)
    assert x.tables == before
    pair = x.n["cash_events"][0].get("balance_pair")
    if conflict=="none":
        assert pair["unused_auto_copy"]==17
    else:
        assert pair is None
