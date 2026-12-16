from copy import deepcopy
import pytest
from app.services.unified_finance_cash_direction import migration_facts
from app.services.unified_finance_source import _digest
from app.services.unified_finance_bridge import match_unposted, inputs
from app.services.unified_finance_period_control import digest
from app.services.unified_finance_classification import outflow_audit


def original():
    stamp="2026-08-02T10:00:00+08:00"
    event=dict(id="alipay:1",transaction_no="n",amount_cents=-38000,account_id="account:A",
               date=stamp[:10],kind="unclassified")
    doc=dict(basis="transaction_statistics",account="A",ok=True,rows=[
        dict(transaction_no="n",original_amount_cents=38000,timestamp=stamp,status="已申请代付",
             direction="支出",fund_status="待支出",refund_cents=0)])
    doc["evidence_hash"]=digest(doc)
    return dict(account_control_evidence=dict(documents=[doc]),normalized=dict(
        master_controls={},cash_events=[event],
        gaps=[{"id":"expense_allocation_required:alipay:1"},{"id":"other"}],
        period_expense_candidates=[dict(cash_event_id="alipay:1"),dict(cash_event_id="alipay:2")]),
        tables=dict(alipay_flows=[dict(id=1,transaction_time=stamp)]))


def test_remove_only_unposted():
    s=original()
    norm=s["normalized"]
    excluded=match_unposted(s)
    assert excluded=={"alipay:1"} and norm["gaps"]==[{"id":"other"}]
    assert norm["period_expense_candidates"]==[dict(cash_event_id="alipay:2")]
    del norm["master_controls"]
    rows,checks=outflow_audit(norm,{"datasets":{}},unposted=excluded)
    assert not checks and rows[0]["amount_cents"]==rows[0]["pending_cents"]==0
    assert not rows[0]["needs_review"] and norm["cash_events"][0]["amount_cents"]==-38000


@pytest.mark.parametrize("key,row",[
    ("payments",dict(cash_event_id="alipay:1")),
    ("payments",dict(refund_cash_event_ids=["alipay:1"])),
    ("budgets",dict(fund_cash_event_ids=["alipay:1"])),
    ("period_expense_candidates",dict(cash_event_id="alipay:1",deduplication_confirmed=True)),
    ("components",dict(source_basis={"payment_cash_id":"alipay:1"}))])
def test_never_suppress_conflicting_payment(key,row):
    s=original()
    s["normalized"][key]=[row]
    with pytest.raises(ValueError,match="原件无收支"):
        match_unposted(s)


def data():
    t="2026-01-05T08:00:00+08:00"
    d="2026-06-07T00:00:00+08:00"
    r=dict(id=1,account="爱群号",transaction_type="转账",transaction_no="x",balance="70",amount="-10",reconciliation_type="customer_payment")
    c=dict(id=2,account="企业号",transaction_type="交易退款",transaction_no="y",balance="5",amount="-5",transaction_time=t,created_at=d)
    rows=[dict(flow_id=1,expected_amount_cents=-1000,source=dict(document_id="a",row=3,
        original_transaction_time="2026-02-10 10:00:00",original_balance="70",
        original_transaction_no="x",original_transaction_type="转账"))]
    dates=dict(source_documents=[dict(document_id="a",account="爱群号",sha256="a"*64)],rows=rows,rows_sha256=_digest(rows))
    facts=dict(incoming=[[1,3,"2026-02-10 09:00:00",6000]],sha256="a"*64,
               signed=[[3,"2026-03-21","y",-500,500],[4,"2026-03-20","z",100,1000]],migrated=[[3,2,t,d,[]]])
    return dict(alipay_flows=[r,c]),facts,dates


def check(t,f,d):
    return migration_facts(t,dict(migration_statement={**f,"digest":_digest(f)}),d)


def test_paired_balance_operands_and_date():
    t,f,d=data()
    copy=deepcopy(t)
    incoming,dates,mirrors=check(t,f,d)
    assert incoming[1]["amount_cents"]==1000 and dates[2]["transaction_time"]=="2026-03-21"
    assert not mirrors and t==copy
    e=dict(id="alipay:1",direction_basis=incoming[1],account_id="account:爱群号",date="2026-02-10",amount_cents=1000)
    calc=type("Stub",(),dict(base_row=staticmethod(lambda r:r)))
    row=inputs(calc,{"datasets":{"cash_events":[e]}})["calculation_16"][0]
    assert row["本笔余额分"]-row["前笔余额分"]==1000 and row["原流水分"]==-1000 and row["原件依据"]=="余额差"


@pytest.mark.parametrize("what",["duplicate","date","time","balance","amount","counterparty_type","chain","mismatch","missing"])
def test_migration_stale(what):
    t,f,d=data()
    a,c=t["alipay_flows"]
    if what=="duplicate":t["alipay_flows"].append(dict(c,id=5))
    if what=="date":c["transaction_time"]="2026-01-07"
    if what=="time":f["incoming"][0][2]="2026-02-11 09:00:00"
    if what=="balance":a["balance"]="77"
    if what=="amount":a["amount"]="-14"
    if what=="counterparty_type":a["transaction_type"]="支出"
    if what=="chain":f["signed"][1][-1]=997
    if what=="mismatch":f["sha256"]="b"*64
    if what=="missing":t["alipay_flows"].pop()
    with pytest.raises(ValueError):
        check(t,f,d)


def test_refund_mirror_needs_exact_later_original():
    t,f,d=data()
    c=t["alipay_flows"][1]
    t["alipay_flows"].append(dict(c,id=3,created_at="2026-06-12",transaction_time="2026-03-21"))
    f["migrated"][0][-1]=[3]
    assert check(t,f,d)[2]=={2:3}
    t["alipay_flows"][2]["transaction_type"]="交易付款"
    with pytest.raises(ValueError):
        check(t,f,d)
