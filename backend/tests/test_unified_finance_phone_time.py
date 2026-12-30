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
