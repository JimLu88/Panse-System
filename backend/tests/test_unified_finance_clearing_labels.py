"""The cash page reuses the existing pending allocation, never a second cost."""
from copy import deepcopy

import pytest

from app.services.unified_finance_classification import outflow_audit


def display(source="pending_review", *, overrides=None, duplicate=False, **changes):
    entry = dict(id="alipay:10", source_id="alipay_flows:10", account_id="account:A",
                 source_category=source, date="2026-11-01", amount_cents=-60600,
                 kind="unclassified", name="采购")
    entry.update(changes)
    row = dict(id="cash-cost:10", month="2026-11", amount_cents=60600, category="wood",
               source_id="alipay_flows:10", cash_event_id="alipay:10",
               deduplication_confirmed=False, treatment="existing_cost_reserve_pending_allocation")
    row.update(overrides or {})
    candidates = [row, dict(row, id="other")] if duplicate else [row]
    raw = dict(cash_events=[entry], period_expense_candidates=candidates)
    before = deepcopy(raw)
    rows, _ = outflow_audit(raw, {"datasets": {}})
    assert raw == before
    return rows[0]


@pytest.mark.parametrize("source", ["pending_review", "other", "customer_payment", "logistics"])
def test_clearing_source_drives_display_only(source):
    row = display(source)
    assert row["category"] == "木作" and row["source_category"] == source
    assert row["needs_review"] and row["issues"] and "待核销" in row["treatment"]
    assert row["pending_cents"] == 60600 and row["settled_cents"] == row["reserved_cents"] == 0


def test_explicit_daily_operation():
    row = display("customer_payment", overrides=dict(id="daily_operations:9", source_id="daily_operations:9", category="安装"))
    assert row["category"] == "安装" and row["direction"] == "支出"
    assert "支出" in row["issues"][0]


@pytest.mark.parametrize("invalid", [
    dict(amount_cents=60601), dict(amount_cents=600), dict(amount_cents=60600.0),
    dict(source_id="alipay_flows:11"), dict(cash_event_id="alipay:11"),
    dict(category=""), dict(source_id="daily_operations:4"), dict(treatment="unknown"),
    dict(deduplication_confirmed=None)])
def test_unproven_display_unchanged(invalid):
    assert display(overrides=invalid)["category"] == "待核杂费"


def test_multiple_candidates_and_inbound():
    assert display(duplicate=True)["category"] == "待核杂费"
    assert display("customer_payment", amount_cents=60600)["category"] == "客户付款"
    assert display("customer_payment", duplicate=True)["category"] == "支出性质待核"
    assert display(kind="internal_transfer")["category"] == "内部往来待配对"


def test_manual_salary_does_not_suggest_customer_income():
    row = display("customer_payment", manual_salary_reference=True)
    assert row["category"] == "工资流水待核" and row["needs_review"]
    assert row["amount_cents"] == -60600


@pytest.mark.parametrize('case', ['full', 'short', 'missing', 'duplicate', 'mismatch', 'unconfirmed'])
def test_full_refund_uses_verified_payment_for_display_only(case):
    debit = dict(id='alipay:10', source_id='alipay_flows:10', account_id='account:A',
                 source_category='customer_payment', date='2026-11-01', amount_cents=-60600,
                 kind='unclassified', name='采购')
    credit = dict(debit, id='alipay:11', source_id='alipay_flows:11', amount_cents=60600,
                  source_category='refund_in')
    payment = dict(id='payment:alipay:10', cash_event_id=debit['id'], refund_cash_event_ids=[credit['id']])
    proof = dict(id='full-refund:alipay:10', cash_event_id=debit['id'], amount_cents=60600,
                 category='原支出已全额退回', deduplication_confirmed=True)
    verified = dict(id=payment['id'], paid_cents=60600, refunded_cents=60600)
    if case=='short':
        verified['refunded_cents'] -= 1
    if case=='mismatch':
        payment['cash_event_id'] = 'alipay:12'
    if case=='unconfirmed':
        proof['deduplication_confirmed'] = False
    raw = dict(cash_events=[debit, credit], payments=[payment],
               period_expense_candidates=[proof, dict(proof)] if case=='duplicate' else [proof])
    before = deepcopy(raw)
    rows, _ = outflow_audit(raw, {'datasets': {'payments': [] if case=='missing' else [verified]}})
    assert raw == before
    row, = [r for r in rows if r['id']==debit['id']]
    assert row['source_category']=='customer_payment'
    assert row['amount_cents']==-60600
    assert (row['category']=='原支出已全额退回') == (case=='full')
    if case=='full':
        assert not row['needs_review'] and row['cleared_cents']==60600
