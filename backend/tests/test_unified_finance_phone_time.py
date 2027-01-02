import pytest

from app.services.unified_finance_cash_direction import phone_time_facts
from app.services.unified_finance_hash import canonical_digest
from app.services.unified_finance_source import build_snapshot
from app.services.unified_finance_period_control import capture_archive_controls


def example():
    doc = "a" * 64
    row = dict(id=1, account="主力号", transaction_no="1"*28, transaction_type="转账红包",
               amount="-10.01", transaction_time="2026-07-01T06:00:00+08:00")
    case = dict(flow_id=1, source_line=25, document_sha256=doc, transaction_no=row["transaction_no"],
                kind="转账红包", state="交易成功", merchant_no="", cents=1001, direction="支出",
                timestamp="2026-06-30 22:00:00", recorded="2026-07-01T06:00:00")
    evidence = dict(schema="panse.phone-repayment-evidence.v1", documents={doc: {"verified_original":True}},
                    phone_time_rows=[case], phone_time_digest=canonical_digest([case]))
    return {"alipay_flows":[row]}, evidence


def test_verified_beijing_clock_and_unchanged_debit():
    tables, evidence = example()
    snap = build_snapshot(source=dict(tables=tables, settings=[], as_of="2026-07-31"),
                          cash_direction_evidence=evidence)
    ev, = snap["normalized"]["cash_events"]
    assert ev["date"] == "2026-06-30" and ev["amount_cents"] == -1001
    assert snap["tables"] == tables and tables["alipay_flows"][0]["transaction_time"].startswith("2026-07-01")
    assert snap == build_snapshot(source=snap)
    audit = capture_archive_controls(snap, as_of="2026-07-31", read_archive=lambda _:None,
                                     months=["2026-06","2026-07"])
    assert "raw_normalized_cash_date_conflict" not in str(audit)


@pytest.mark.parametrize("change", [
    {"account":"企业号"}, {"amount":"10.01"}, {"amount":"-10.00"}, {"balance":0},
    {"transaction_time":"2026-07-01T06:00:01+08:00"}, {"transaction_type":"其他"},
    {"transaction_no":"2"*28}, {"platform_order_no":"123"}, {"related_order_no":"123"},
])
def test_phone_time_live_conflict(change):
    tables, evidence = example()
    tables["alipay_flows"][0].update(change)
    with pytest.raises(ValueError):
        phone_time_facts(tables, evidence)


@pytest.mark.parametrize("change", ["duplicate", "duplicate_line", "direction", "digest", "unverified", "closed"])
def test_phone_time_proof_overlap(change):
    tables, evidence = example()
    if change == "duplicate":
        tables["alipay_flows"].append(dict(tables["alipay_flows"][0], id=2))
    if change == "duplicate_line":
        evidence["phone_time_rows"] *= 2
    if change == "direction":
        evidence["rows"] = [{"flow_id":1}]
    if change == "unverified":
        evidence["documents"] = {}
    if change == "closed":
        evidence["phone_time_rows"][0]["state"] = "交易关闭"
    evidence["phone_time_digest"] = "" if change == "digest" else canonical_digest(evidence["phone_time_rows"])
    with pytest.raises(ValueError):
        phone_time_facts(tables, evidence)

def returned():
    tables, evidence = example()
    debit, = tables["alipay_flows"]
    number = "20260630" + "2"*20
    debit.update(transaction_no=number, related_order_no="merchant", counterparty="vendor",
                 transaction_type="生活服务")
    credit = dict(debit, id=2, transaction_no=number+"_R"+"9"*28, transaction_type="退款",
                  reconciliation_type="refund_in", amount="10.01", transaction_time="2026-07-02T03:00:00+08:00")
    tables["alipay_flows"].append(credit)
    payment, = evidence["phone_time_rows"]
    payment.update(refund_peer_id=2, transaction_no=number, merchant_no="merchant",
                   state="交易关闭", kind="生活服务")
    refund = dict(payment, flow_id=2, refund_peer_id=1, source_line=21, kind="退款",
                  transaction_no=credit["transaction_no"], state="退款成功", direction="不计收支",
                  timestamp="2026-07-01 19:00:00", recorded="2026-07-02T03:00:00")
    evidence["phone_time_rows"] = [refund, payment]
    evidence["phone_time_digest"] = canonical_digest(evidence["phone_time_rows"])
    return tables, evidence


def test_full_return_keeps_two_postings_and_original_time_in_balance_bridge():
    from app.services.unified_finance_bridge import _timestamps
    from copy import deepcopy
    tables, evidence = returned()
    before = deepcopy(tables)
    snap = build_snapshot(source=dict(tables=tables, settings=[], as_of="2026-07-31"),
                          cash_direction_evidence=evidence)
    events = snap["normalized"]
    assert _timestamps(snap, events) == {"alipay:1": "2026-06-30T22:00:00", "alipay:2": "2026-07-01T19:00:00"}
    assert sorted(v["amount_cents"] for v in events["cash_events"]) == [-1001, 1001]
    assert tables == before == snap["tables"]
    assert build_snapshot(source=snap) == snap
    audit = capture_archive_controls(snap, as_of="2026-07-31", read_archive=lambda _:None,
                                     months=["2026-06","2026-07"])
    assert "raw_normalized_cash_date_conflict" not in str(audit)
    events["cash_events"][0]["date_basis"]["original_timestamp"] = "2026-06-30T01:00:00+08:00"
    with pytest.raises(ValueError, match="phone_time_bridge"):
        _timestamps(snap, events)


@pytest.mark.parametrize("change", ["missing", "reused", "partial", "wrong_id", "wrong_kind",
                                    "counterparty", "merchant", "account", "early", "other_document",
                                    "extra_return", "extra_merchant", "no_refund", "wrong_sign"])
def test_original_return_pair_time_rejects_ambiguity(change):
    tables, evidence = returned()
    bank = tables["alipay_flows"]
    debit, credit = bank
    refund, payment = evidence["phone_time_rows"]
    if change == "missing":
        evidence["phone_time_rows"].pop()
    elif change == "reused":
        refund["refund_peer_id"] = 2
    elif change == "partial":
        credit["amount"], refund["cents"] = "10.00", 1000
    elif change == "wrong_id":
        credit["transaction_no"] = refund["transaction_no"] = "1"*28+"_R"+"9"*28
    elif change == "wrong_kind":
        refund["kind"] = credit["transaction_type"] = "收入"
    elif change == "counterparty":
        debit["counterparty"] = "different"
    elif change == "merchant":
        credit["related_order_no"] = refund["merchant_no"] = "other"
    elif change == "account":
        debit["account"] = "企业号"
    elif change == "early":
        credit["transaction_time"] = "2026-07-01T02:00:00+08:00"
        refund.update(timestamp="2026-06-30 18:00:00", recorded="2026-07-01T02:00:00")
    elif change == "other_document":
        evidence["documents"]["b"*64] = {"verified_original": True}
        refund["document_sha256"] = "b"*64
    elif change == "extra_return":
        bank.append(dict(credit, id=3, transaction_no=debit["transaction_no"]+"_R"+"7"*28, related_order_no="other"))
    elif change == "extra_merchant":
        bank.append(dict(credit, id=3, transaction_no="3"*28))
    elif change == "no_refund":
        refund["state"] = "处理中"
    elif change == "wrong_sign":
        credit["amount"] = "-10.01"
    evidence["phone_time_digest"] = canonical_digest(evidence["phone_time_rows"])
    with pytest.raises(ValueError):
        phone_time_facts(tables, evidence)


@pytest.mark.parametrize("original,stored", [
    ("2026-06-30 08:15:31", "2026-06-30T16:15:31"),
    ("2026-06-30 22:00:00", "2026-07-01T06:00:00"),
])
def test_feishu_cash_timecode_uses_phone_timestamp(original, stored):
    from app.services.unified_finance_bridge import inputs, LEDGER
    from types import SimpleNamespace
    tables, evidence = example()
    tables["alipay_flows"][0]["transaction_time"] = stored + "+08:00"
    evidence["phone_time_rows"][0].update(timestamp=original, recorded=stored)
    evidence["phone_time_digest"] = canonical_digest(evidence["phone_time_rows"])
    snap = build_snapshot(source=dict(tables=tables, settings=[], as_of="2026-07-31"),
                          cash_direction_evidence=evidence)
    calc = SimpleNamespace(base_row=lambda x: {})
    result = {"datasets": {"cash_events": snap["normalized"]["cash_events"]}}
    line, = inputs(calc, result, snap)[LEDGER]
    assert line["日期"] == original[:10]
    assert line["流水时码"] == int("".join(c for c in original if c.isdigit()))
    assert line["原流水分"] == -1001
    result["datasets"]["cash_events"][0].pop("date_basis")
    with pytest.raises(ValueError, match="phone_time_bridge"):
        inputs(calc, result, snap)
