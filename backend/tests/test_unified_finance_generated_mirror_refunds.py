from copy import deepcopy
import pytest
from app.services.unified_finance_source import build_snapshot
from app.services.unified_finance_engine import calculate
from tests.test_unified_finance_settlement_evidence import source
from tests.test_unified_finance_pending_purchase_refund import rows


def data(kind):
    debit, credit = rows()
    number = debit['transaction_no']
    debit.update(reconciliation_type="customer_payment",
                 transaction_type="生活服务" if kind == "daily_operations" else "家居家装")
    credit.update(transaction_no=number+"_R20260801000012345678", transaction_type="退款")
    ref = dict(id=12, amount="100", alipay_flow_no=number, payment_method="支付宝")
    if kind == "daily_operations":
        ref.update(record_date="2026-07-02", item="P2026070200000000123456789012",
                   category="服务费", expense_type="生活服务",
                   payment_account="支付宝-主力号", recipient=debit["counterparty"])
    else:
        ref.update(purchase_type="存疑(系统按流水自动归类)", purchase_date="2026-07-02",
                   purchase_no="P12", total_amount="100", supplier=debit["counterparty"])
    return source(alipay_flows=[debit, credit], **{kind:[ref]})


@pytest.mark.parametrize("kind", ["daily_operations","part_purchases"])
def test_exact_mirror_only(kind):
    v = data(kind)
    before = deepcopy(v)
    early = build_snapshot(source=v, as_of="2026-07-31")
    assert not any(p.get("full_refund") for p in early["normalized"]["payments"])
    out = build_snapshot(source=v, as_of="2026-08-31")
    r = calculate(out)["datasets"]
    assert v == before
    assert out["normalized"]["payments"][0]["full_refund"]["automatic_spend_mirror"] == kind+":12"
    assert not any(g["id"] == "expense_allocation_required:alipay:1" for g in out["normalized"]["gaps"])
    assert r["payments"][0]["refunded_cents"] == 10000
    assert not r["payments"][0]["available_cents"]
    assert not r["components"]
    assert [e["amount_cents"] for e in r["cash_events"]] == [-10000,10000]
    debit = next(v for v in r["cash_treatment"] if v["id"] == "alipay:1")
    assert debit["cleared_cents"] == 10000 and not debit["pending_cents"]
    assert all(m["revenue_cents"] == 0 for m in r["months"])


@pytest.mark.parametrize("kind", ["daily_operations","part_purchases"])
@pytest.mark.parametrize("edge", ["duplicate","wrong_day","partial","identity","account","sales","split",
                                  "claim","credit_ref","source","mirror_amount","material","format","platform"])
def test_keep_ambiguous_or_used_flow(kind, edge):
    v = data(kind)
    t = v["tables"]
    ref = t[kind][0]
    debit, credit = t["alipay_flows"]
    if edge == "duplicate": t[kind].append(dict(ref,id=13))
    if edge == "wrong_day": credit.update(transaction_time="2026-06-01T10:00:00+08:00")
    if edge == "partial": credit.update(amount="99.99")
    if edge == "identity": credit.update(counterparty="其他")
    if edge == "account": credit.update(account="佳宝号")
    if edge == "sales": debit["related_order_no"]=credit["related_order_no"]="O1"; t["orders"]=[dict(id=1,order_no="O1",status="cancelled")]
    if edge == "split": t["alipay_flows"].append(dict(credit,id=3,transaction_no=credit["transaction_no"]+"1"))
    if edge == "claim": ref.update(related_order_no="S1")
    if edge == "credit_ref": t["outsourcing_expenses"]=[dict(id=15,alipay_flow_no=credit["transaction_no"])]
    if edge == "source": ref.update(source_file_id=3)
    if edge == "mirror_amount": ref.update(amount="101")
    if edge == "material":
        if kind == "part_purchases": ref.update(material_code="AC-001")
        else: ref.update(payment_account="企业号")
    if edge == "format": credit.update(transaction_no=debit["transaction_no"]+"_xx")
    if edge == "platform": credit.update(platform_order_no="O1")
    out = build_snapshot(source=v, as_of="2026-08-31")
    assert not any(p.get("full_refund")for p in out["normalized"]["payments"])



@pytest.mark.parametrize("link", ["matched", "after_sales", "purchase_cost_links", "part_returns", "order_accessory_items"])
def test_do_not_release_existing_purchase(link):
    v = data("part_purchases")
    t = v["tables"]
    if link == "matched":
        t["alipay_flows"][0]["reconciliation_status"] = "matched"
    elif link == "after_sales":
        t["after_sales_payment_links"] = [{"id":9, "alipay_flow_id":2}]
    elif link == "purchase_cost_links":
        t[link] = [{"id":2, "purchase_id":12}]
    elif link == "part_returns":
        t[link] = [{"id":3, "related_purchase_no":"P12"}]
    else:
        t[link] = [{"id":4, "part_purchase_id":12}]
    from app.services.unified_finance_settlement_evidence import fully_refunded_pending_purchases
    original = build_snapshot(source=data("part_purchases"), as_of="2026-08-31")
    assert not fully_refunded_pending_purchases(t, original["normalized"]["cash_events"])
