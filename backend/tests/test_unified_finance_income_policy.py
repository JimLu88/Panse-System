"""Regression cases for shadow-only income policy and exact evidence."""
from copy import deepcopy
import json

import pytest

from app.services.unified_finance_engine import calculate
from app.services.unified_finance_income_policy import parse_policy, DATE_KEY, deferred
from app.services.unified_finance_order_rules import load_rule_parameters
from app.services.unified_finance_source import build_snapshot
from app.services.unified_finance_pricing import money_cents, resolve_order_pricing


def policy():
    return parse_policy({"小红书收入计入利润":"暂不计入","小红书生效日":"2026-01-01","小红书截止日":"2026-12-31"})


def trial(settings=None, flows=None, **kwargs):
    row=dict(id=1,order_no='X1',platform="小红书",order_date="2026-11-25",paid_amount="2847",
             status="paid",qty=1,wood_cost_est="1400",est_install="80",est_logistics="280",
             est_packing="170",est_parts="240",refund_amount="0")
    row.update(kwargs)
    raw={"observed_at":"2026-12-12T08:00:00+08:00","tables":{"orders":[row],"alipay_flows":flows or []}}
    before=deepcopy(raw)
    s=build_snapshot(source=raw,year=2026,income_settings=policy() if settings is None else settings)
    assert raw==before
    return s,calculate(s)["datasets"]


@pytest.mark.parametrize("platform,day,hold",[
    ("小红书","2025-12-31",False),("小红书","2026-01-01",True),("小红书","2026-12-31",True),
    ("小红书","2027-01-01",False),("淘宝","2026-11-25",False),("其他","2026-11-25",False)])
def test_exact_window(platform,day,hold):
    assert deferred({"platform":platform,"order_date":day},load_rule_parameters(policy())) is hold


def test_refund_and_receipt_held_together_no_cash_write():
    s,d=trial(refund_amount="847")
    o=d["orders"][0]
    assert (o["revenue_cents"],o["receipt_gross_cents"],o["receipt_refund_cents"])==(0,284700,84700)
    assert d["receivables"][0]["expected_cents"]==200000
    assert d["refunds"][0]["amount_cents"]==0 and d["refunds"][0]["receipt_amount_cents"]==84700
    assert d["months"][10]["revenue_cents"]==0 and o["cost_cents"]>=217000
    assert s["normalized"]["parameter_snapshot"][0]["rules"]["小红书收入计入利润"]==0


def test_unknown_not_zero_when_reenabled():
    s,d=trial(paid_amount=None)
    assert d["orders"][0]["receipt_gross_cents"] is None
    assert d["orders"][0]["cost_cents"]==217000
    assert d["orders"][0]["profit_cents"]==-217000
    enabled=dict(policy(),fin_xhs_income_enabled="1")
    assert trial(settings=enabled,paid_amount=None)[1]["orders"][0]["revenue_cents"] is None
    assert trial(settings=enabled)[1]["orders"][0]["revenue_cents"]==284700


def evidence():
    return dict(policy(),**{DATE_KEY:json.dumps([dict(order_no="X1",basis="user confirmed",
        order_date="2026-11-25",paid_cents=284700)])})


def test_verified_date():
    s,d=trial(settings=evidence(),order_date=None)
    assert d["orders"][0]["month"]=="2026-11"
    assert s["tables"]["orders"][0]["order_date"] is None


@pytest.mark.parametrize("changes",[dict(paid_amount="2849"),dict(platform="淘宝"),dict(order_date="2026-11-24")])
def test_evidence_guard(changes):
    with pytest.raises(ValueError,match="冲突"):
        trial(settings=evidence(),**changes)


@pytest.mark.parametrize("key,value",[
 ("fin_xhs_income_enabled","2"),("fin_xhs_income_from","2026-02-29"),("fin_xhs_income_until","2025-01-01"),
 ("fin_sample_paid_divisor","0"),("fin_custom_pct","-1"),("fin_fragment_pct","45.5"),
 ("fin_material_pct","101"),("fin_socket_unit","-1"),("fin_custom_min","0.111")])
def test_invalid_parameters(key,value):
    with pytest.raises(ValueError):
        load_rule_parameters({key:value})


def test_zero_is_not_default():
    p=load_rule_parameters({"fin_custom_pct":"0","fin_socket_unit":0,"fin_sample_freight":0})
    assert p["片段与定制比例百分数"]==p["插座单价分"]==p["样块每单运费分"]==0


@pytest.mark.parametrize("payable,shipping,ok",[("6790.92","250",True),("6790.91","250",False),
    ("6790.92","249.99",False),(None,"250",False),("6790.92",None,False)])
def test_child_plus_buyer_freight(payable,shipping,ok):
    parent=dict(order_no="P",paid_amount="7040.92",buyer_freight=shipping,buyer_payable_amount=payable,
                order_date="2026-11-12",qty=1)
    child=dict(order_no="P",sub_order_no="S",source="import",amount="6790.92",sku_code="A",qty=1)
    price=resolve_order_pricing(parent,{"tables":{"order_details":[child]}})
    assert (price.get("buyer_freight_in_gross_cents")==25000) is ok
    assert parent["paid_amount"]=="7040.92"


@pytest.mark.parametrize("changes,size",[
 ({},2),({"transaction_no":"T2"},3),({"amount":"100.01"},3),({"account":"企业号"},3),
 ({"reconciliation_type":"customer_payment"},3),({"balance":"800"},3)])
def test_transfer_mirror_exact_only(changes,size):
    a=dict(id=1,account="佳宝号",transaction_no="T1",transaction_type="转账",balance="900",amount="100",
           transaction_time="2026-03-05T08:00:00+08:00")
    b=dict(a,id=2,transaction_type="转账红包",balance=None,transaction_time="2026-03-05T09:30:00+08:00")
    c=dict(b,id=3,account="主力号",amount="-100")
    b.update(changes)
    s,d=trial(flows=[a,b,c])
    assert len(d["cash_treatment"])==size
    if size==2:
        assert sum(x["amount_cents"] for x in d["cash_treatment"])==0
        assert all(x["category"]=="内部划账" for x in d["cash_treatment"])
        assert len(s["tables"]["alipay_flows"])==3


from tests.test_unified_finance_api import workspace


def test_parameter_endpoint_immutable_and_minimal(workspace):
    s,d=trial()
    bid=workspace.seed(datasets={"input_parameter_snapshot":s["normalized"]["parameter_snapshot"],
                                 "input_orders":s["normalized"]["orders"]})
    path=f"/api/unified-finance/batches/{bid}/parameters"
    assert workspace.client.get(path).status_code in (401,403)
    resp=workspace.client.get(path,headers=workspace.headers())
    assert resp.status_code==200
    data=resp.json()
    assert data["rules"]["小红书收入计入利润"]==0
    assert data["orders"]==[{"id":"X1","order_date":"2026-11-25","income_deferred":True,"gross_cents":284700}]


def test_legacy_parameter_not_invented(workspace):
    bid=workspace.seed()
    resp=workspace.client.get(f"/api/unified-finance/batches/{bid}/parameters",headers=workspace.headers())
    assert resp.json()=={"orders":[],"rules":None}

def test_existing_single_table_is_never_overwritten():
    from tests.test_unified_finance_formula_topology import Client
    from app.services.unified_finance_formula_topology import topology_generation
    from app.services.unified_finance_formulas import FormulaCalculation
    from app.services.unified_finance_feishu import field
    part={"foundation_04":["foundation_04"]}
    c=Client(part)
    c.state["published_batches"]=["old"]
    original=c.add("foundation_04",field("经营收入分",20,formula_expression="10"))
    for _ in range(2):
        calc=FormulaCalculation(c,1,table_parts=part,formula_generation=topology_generation(part))
        calc.prepare_fields("foundation_04")
        calc.formula("foundation_04","经营收入分","20")
        assert c.fields("foundation_04")["经营收入分"]==original
        assert calc.actual_formula_name("foundation_04","经营收入分")!="经营收入分"
    assert len(c.calls)==1 and c.calls[0][0]=="POST"
