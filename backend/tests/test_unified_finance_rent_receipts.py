from types import SimpleNamespace
from hashlib import sha256
import pytest

from app.services import unified_finance_parameters as params
from app.services import unified_finance_settlement_evidence as evidence


def packet(amount=350000):
    annual = dict(id="fixed:2026:fixed-rule:0", category="房租", frequency="total",
                  source="system_settings.fin_fixed_cost_items", start_month="2026-01",
                  end_month="2026-12", active_from_month="2026-01", active_until_month="2026-12",
                  amount_cents=4000000, rule_version="original")
    events, proofs, flows, candidates, gaps = {}, [], [], [], []
    for i in (1,2):
        tx = str(i)*26
        day = f"2026-{9+i}-01"
        eid = f"alipay:{i}"
        sid = f"alipay_flows:{i}"
        flows.append(dict(id=i, transaction_no=tx, amount=str(-amount//100), transaction_time=day,
                          account="主力号", counterparty="房东", reconciliation_type="rent",
                          reconciliation_status="open"))
        events[eid] = dict(id=eid, account_id="account:主力号", date=day, source_id=sid,
                           transaction_no=tx, kind="unclassified", source_category="rent", amount_cents=-amount)
        proofs.append(dict(flow_id=i, alert_id=10+i, line=i, transaction=sha256(tx.encode()).hexdigest(),
                           statement=str(i)*64, original="b"*64, document="a"*64, scope=[1,2], amount=amount,
                           confirmed="2026-12-24", annual_rule="original", annual_cents=4000000))
        candidates.append(dict(id=f"cash-cost:{i}", month=day[:7], category="房租", source_id=sid,
                               cash_event_id=eid, amount_cents=amount, deduplication_confirmed=False,
                               treatment="existing_cost_reserve_pending_allocation"))
        gaps.append(dict(id="expense_allocation_required:"+eid, month=day[:7], code="expense_allocation_required"))
    facts = [dict(payment=evidence.rent_receipt_key(row,p), documents=[p["document"],p["statement"]])
             for row,p in zip(flows,proofs)]
    proof = dict(facts=facts, digest=params.cost.digest(facts))
    rows = [dict(规则="房租年额（元）",类型=params.MONEY,设置="40000",生效值=4000000,处理说明="年租")]
    spec = dict(shape=params.shape(rows))
    switch = dict(params.plan_rent_receipts(rows,spec,proof)["append"], 生效值=1)
    plan = params.plan_rent_receipts(rows+[switch],spec,proof)["verified_spec"]
    master = dict(params.rent_scope({params.RENT_CLEAR:switch},plan),rent=4000000)
    return SimpleNamespace(master=master, tables=dict(alipay_flows=flows), cash_by_id=events,
        budget_cash_ids=set(), source=dict(verified_rent_evidence=proofs,
            cash_direction_evidence=dict(documents={"a"*64:dict(verified_original=True)})),
        n=dict(fixed_expenses=[annual], period_expense_candidates=candidates, gaps=gaps, payments=[], components=[]))


def test_full_annual_accrual_clears_evidenced_cash_only_once():
    n = packet()
    for _ in range(2):
        evidence.clear_annual_rent(n)
        assert not n.n["gaps"] and not n.n["payments"] and not n.n["components"]
        assert [e["annual_rent_id"] for e in n.cash_by_id.values()]==["fixed:2026:fixed-rule:0"]*2
        assert sum(e["amount_cents"] for e in n.cash_by_id.values()) == -700000
        assert all(e["deduplication_confirmed"] for e in n.n["period_expense_candidates"])


@pytest.mark.parametrize("bad", ["paused","overpaid","missing","duplicate","cross_year","repaid","prepaid",
    "supplier","delivery","split","reused","refund","document","incomplete","account","stale","duplicate_alert","duplicate_line","duplicate_statement"])
def test_conflict_preserves_entire_rent_group(bad):
    n = packet(2000100 if bad=="overpaid" else 350000)
    rows = n.tables["alipay_flows"]
    proofs = n.source["verified_rent_evidence"]
    f = rows[0]
    if bad=="paused": n.master["rent_receipt_keys"]=[]
    if bad=="missing": proofs.pop()
    if bad=="duplicate": proofs.append(proofs[1])
    if bad=="cross_year":
        f["transaction_time"] = n.cash_by_id["alipay:1"]["date"] = "2027-10-01"
        n.n["gaps"][0]["month"]=n.n["period_expense_candidates"][0]["month"]="2027-10"
        n.master["rent_receipt_keys"].append(evidence.rent_receipt_key(f,proofs[0]))
    if bad=="repaid": rows.append(dict(id=3,amount="3500",counterparty=f["counterparty"],account=f["account"]))
    if bad=="prepaid": n.tables["prepay_ledgers"]=[dict(pay_no=f["transaction_no"])]
    if bad=="supplier": n.tables["supplier_bill_payments"]=[dict(flow_id=1)]
    if bad=="delivery": n.tables["delivery_notes"]=[dict(alipay_flow_no=f["transaction_no"])]
    if bad=="split": rows.append(dict(id=4,transaction_no=f["transaction_no"]+"_1"))
    if bad=="reused": n.n["payments"].append(dict(cash_event_id="alipay:1"))
    if bad=="refund": n.n["payments"].append(dict(refund_cash_event_ids=["alipay:1"]))
    if bad=="document": n.source["cash_direction_evidence"]["documents"]={}
    if bad=="incomplete": n.n["fixed_expenses"][0]["active_from_month"]="2026-02"
    if bad=="account": f["account"]="企业号"
    if bad=="stale": f["remark"]="已更改"
    if bad.startswith("duplicate_"):
        field = {"duplicate_alert":"alert_id","duplicate_line":"line","duplicate_statement":"statement"}[bad]
        proofs[0][field]=proofs[1][field]
        n.master["rent_receipt_keys"].append(evidence.rent_receipt_key(f,proofs[0]))
    evidence.clear_annual_rent(n)
    assert len(n.n["gaps"])==2
    assert all("annual_rent_id" not in e for e in n.cash_by_id.values())
    assert not any(e["deduplication_confirmed"] for e in n.n["period_expense_candidates"])
