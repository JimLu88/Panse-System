"""Receipt-backed routing cannot confirm an installation, post cost or mutate the original payment."""
from copy import deepcopy

import pytest

from app.services import unified_finance_parameters as mp
from app.services.unified_finance_classification import delivery_payment_key
from app.services.unified_finance_source import _Normalizer
from tests.test_unified_finance_source import make_source, flow


def source():
    return make_source(alipay_flows=[flow(reconciliation_type="boguan_payment", reconciliation_status="open",
                                         remark="某客户送装", counterparty="某服务商")],
        after_sales_payment_links=[dict(id=2, alipay_flow_id=1, status="proposed", version=1,
            order_id=3, category="onsite_service", accounting_target="order_install", allocated_amount="100")])


def proof():
    t = source()["tables"]
    key = delivery_payment_key(t["alipay_flows"][0], dict(date="2026-05-01", amount_cents=-10000),
                               t["after_sales_payment_links"][0])
    rows = [dict(payment=key, documents=["a"*64])]
    return dict(facts=rows, digest=mp.cost.digest(rows))


def read(enabled=True):
    rows = [dict(规则="取消状态", 类型=mp.TEXT, 设置="关闭", 生效值=2, 处理说明="test")]
    spec = dict(shape=mp.shape(rows))
    change = mp.plan_delivery_review(rows, spec, proof())
    assert change["verified_spec"] is None
    row = {**change["append"], "生效值":int(enabled), "设置":"启用" if enabled else "暂停"}
    result = mp.plan_delivery_review(rows+[row], spec, proof())
    assert not result["append"]
    return mp.delivery_scope({mp.DELIVERY_REVIEW:row}, result["verified_spec"])


def run(raw, master):
    before = deepcopy(raw)
    n = _Normalizer(raw, "2026-06-01", 2026)
    n.master = master
    n.normalize_cash()
    n.normalize_flow_expenses()
    assert raw == before
    return n.n


def test_delivery_retains_every_amount_and_allocation_gap():
    a, b = run(source(), read()), run(source(), read(False))
    assert b == run(source(), None)
    x, = a["period_expense_candidates"]
    assert x["category"] == "物流" and not x["deduplication_confirmed"]
    assert x["amount_cents"] == 10000 and not a["components"] and not a["payments"]
    assert a["cash_events"][0]["source_category"] == "boguan_payment"
    assert any(g["code"] == "expense_allocation_required" and g["blocking"] for g in a["gaps"])
    x["category"] = "配件"
    assert a == b


@pytest.mark.parametrize("edit", [dict(status="confirmed"), dict(status="rejected"), dict(version=2),
    dict(order_id=None), dict(decided_by="staff"), dict(decided_at="2026-05-02"), dict(allocated_amount="99"),
    dict(allocated_amount=None), dict(category="return_service"), dict(wanshifu_order_id=5), dict(after_sales_id=7)])
def test_proposal_changed(edit):
    raw = source()
    raw["tables"]["after_sales_payment_links"][0].update(edit)
    assert run(raw, read()) == run(raw, None)


@pytest.mark.parametrize("edit", [dict(remark="非送装"), dict(amount="-99"), dict(counterparty="乙"),
    dict(transaction_no="T2"), dict(account="其他号"), dict(related_order_no="O2"), dict(reconciliation_type="parts"),
    dict(transaction_time="2026-05-01T10:00:01+08:00"), dict(reconciliation_status="matched")])
def test_unreviewed_flow_keeps_original_route(edit):
    raw = source()
    raw["tables"]["alipay_flows"][0].update(edit)
    assert run(raw, read()) == run(raw, None)


@pytest.mark.parametrize("table,row", [("after_sales_payment_links",dict(id=8, alipay_flow_id=1)),
    ("part_purchases",dict(alipay_flow_no="T1")), ("packing_payment_allocations",dict(alipay_flow_id=1)),
    ("supplier_bill_payments",dict(flow_id=1)), ("alipay_flows",flow(id=8,transaction_no="T1_refund",amount="5"))])
def test_other_claims_or_refunds_do_not_change_category(table,row):
    raw = source()
    raw["tables"].setdefault(table, []).append(row)
    assert run(raw, read()) == run(raw, None)


def test_missing_or_invalid_master_and_unsettled_formula():
    assert mp.delivery_scope({}, {}) == {}
    r = dict(规则=mp.DELIVERY_REVIEW, 类型=mp.FLAG, 设置="启用", 生效值=1, 处理说明=mp.DELIVERY_HELP)
    p = proof()
    for row, data in [(None,p),(r,None),(r,dict(p,digest="a"*64)),(dict(r,生效值=0),p),(dict(r,处理说明="换"),p),
                      (r,dict(facts=p["facts"]*2,digest=mp.cost.digest(p["facts"]*2)))]:
        with pytest.raises(ValueError):
            mp.delivery_scope({mp.DELIVERY_REVIEW:row}, {"delivery_documents":data})
