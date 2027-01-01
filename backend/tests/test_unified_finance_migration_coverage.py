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

def transfer_proof(with_balance=False):
    from app.services.unified_finance_cash_direction import transfer_source_digest
    t, f, d = data()
    r = t["alipay_flows"][0]
    r.update(reconciliation_status="open", related_order_no="unrelated-raw-value")
    p = dict(id=3, transaction_no="20260210000000123456789012345678",
             account="主力号", transaction_type="手机账单支出", amount="-10",
             transaction_time="2026-02-10T09:59:55+08:00", reconciliation_status="open",
             reconciliation_type="internal_transfer")
    t["alipay_flows"].append(p)
    doc = d["rows"][0]
    doc["source"].update(original_amount="10", row=39)
    doc["expected_balance_cents"]=7000
    d["rows_sha256"]=_digest(d["rows"])
    f["incoming"]=[[1,39,"2026-02-10 09:00:00",6000]] if with_balance else []
    f["transfer_cells"]=[dict(payment_id=3, receipt_id=1, document_id="a",
        receipt_row=39, reference_row=3, reference=p["transaction_no"], elapsed_seconds=5,
        receipt_digest=transfer_source_digest(r), payment_digest=transfer_source_digest(p))]
    from app.services.unified_finance_cash_direction import transfer_cell_digest
    proof = f["transfer_cells"][0]
    proof["cell_digest"] = transfer_cell_digest(f["sha256"], doc["source"], proof)
    return t, f, d


@pytest.mark.parametrize("balance", [True,False])
def test_transfer_cells_preserve_migration_and_show_source_in_feishu(balance):
    t,f,d=transfer_proof(balance)
    untouched=deepcopy((t,f,d))
    result=check(t,f,d)[0][1]
    assert (t,f,d)==untouched
    assert result["amount_cents"]==1000 and result["peer_id"]==3
    assert result["verified_reference"]==t["alipay_flows"][2]["transaction_no"]
    assert result["row"]==39 and result["reference_row"]==3
    event=dict(id="alipay:1",direction_basis=result,account_id="account:爱群号",
               date="2026-02-10",amount_cents=1000,kind="internal_transfer")
    calc=type("Stub",(),dict(base_row=staticmethod(lambda r:r)))
    line=inputs(calc,{"datasets":{"cash_events":[event]}})["calculation_16"][0]
    assert line["原件依据"]==("余额差" if balance else "划转收款")
    assert line["原流水分"]==-1000 and line["收支类型"]=="内部划转"


def test_transfer_cells_do_not_guess_an_offset():
    t,f,d=transfer_proof()
    del f["transfer_cells"]
    assert not check(t,f,d)[0]


@pytest.mark.parametrize("bad",[
    "cell","copy","receipt_stamp","duplicate","peer_duplicate","receipt_duplicate","row","doc","claimed","amount","raw",
    "time","remark","same_account","payment_status","order","ref","source","money","balance",
    "receipt_category","payment_category","purchase","allocation","prepay","claimed_peer","time_diff",
])
def test_transfer_cells_reject_stale_or_ambiguous_inputs(bad):
    from app.services.unified_finance_cash_direction import transfer_source_digest
    t,f,d=transfer_proof()
    bills=t["alipay_flows"]
    r,_,p=bills
    item=f["transfer_cells"][0]
    if bad=="duplicate": f["transfer_cells"].append(deepcopy(item))
    if bad=="cell": item["reference_row"]+=1
    if bad=="copy": bills.append(dict(p,id=4,transaction_no=p["transaction_no"]+"_2"))
    if bad=="receipt_stamp":
        d["rows"][0]["source"]["original_transaction_time"]="2026-02-10 10:00:01"
        d["rows_sha256"]=_digest(d["rows"])
        item["elapsed_seconds"]=6
    if bad=="peer_duplicate": bills.append(dict(p,id=4))
    if bad=="receipt_duplicate": bills.append(dict(r,id=4))
    if bad=="row": item["receipt_row"]=40
    if bad=="doc": item["document_id"]="other"
    if bad=="claimed": t["after_sales_payment_links"]=[{"alipay_flow_id":1}]
    if bad=="purchase": t["part_purchases"]=[{"alipay_flow_no":p["transaction_no"]}]
    if bad=="allocation": t["supplier_bill_payments"]=[{"flow_id":1}]
    if bad=="prepay": t["prepay_ledgers"]=[{"pay_no":r["transaction_no"]}]
    if bad=="claimed_peer": t["packing_payment_allocations"]=[{"alipay_flow_id":3}]
    if bad=="amount": p["amount"]="-9.99"
    if bad=="raw": r["related_order_no"]="changed"
    if bad=="time": p["transaction_time"]="2026-02-10T10:00:01+08:00"
    if bad=="time_diff": item["elapsed_seconds"]=4
    if bad=="remark": p["remark"]="changed"
    if bad=="same_account": p["account"]="爱群号"
    if bad=="payment_status": p["reconciliation_status"]="matched"
    if bad=="order": r["platform_order_no"]="1234"
    if bad=="ref": item["reference"]="20260210000000"
    if bad=="source": d["rows"][0]["source"]["original_transaction_time"]="2026-02-09 10:00:00"
    if bad=="money": d["rows"][0]["source"]["original_amount"]="9"
    if bad=="balance": r["balance"]="69.99"
    if bad=="receipt_category": r["reconciliation_type"]="refund"
    if bad=="payment_category": p["reconciliation_type"]="factory_payment"
    d["rows_sha256"]=_digest(d["rows"])
    if bad not in {"raw","remark"}:
        item.update(receipt_digest=transfer_source_digest(r),payment_digest=transfer_source_digest(p))
    with pytest.raises(ValueError,match="migration_transfer_cell"):
        check(t,f,d)

def test_transfer_cells_equivalent_timezone():
    t,f,d=transfer_proof()
    t["alipay_flows"][2]["transaction_time"]="2026-02-10T01:59:55+00:00"
    assert check(t,f,d)[0][1]["peer_id"]==3


def test_transfer_cells_delivery_reference_is_captured_and_blocks_reuse():
    from app.services.unified_finance_source_catalog import CATALOG_TABLE_COLUMNS
    assert "alipay_flow_no" in CATALOG_TABLE_COLUMNS["delivery_notes"]
    t,f,d=transfer_proof()
    t["delivery_notes"]=[{"alipay_flow_no":t["alipay_flows"][2]["transaction_no"]}]
    with pytest.raises(ValueError, match="migration_transfer_cell_stale"):
        check(t,f,d)
