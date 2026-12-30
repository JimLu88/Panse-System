from copy import deepcopy
from datetime import date
import json

import pytest
from sqlalchemy import event

from app.services.unified_finance_source import build_snapshot, snapshot_from_session


def make_source(**tables):
    return {"observed_at": "2026-12-02T08:00:00+08:00", "tables": tables, "settings": []}


def order(**overrides):
    return dict({"id": 1, "order_no": "O1", "order_date": "2026-05-01", "qty": 1,
        "sku_code": "SKU1", "paid_amount": "1000", "refund_amount": "0", "status": "completed",
        "wood_cost_est": "100", "est_parts": "20", "est_packing": "10", "est_logistics": "30",
        "est_install": "40", "theoretical_cost": "200"}, **overrides)


def flow(**overrides):
    return dict({"id": 1, "account": "主力号", "transaction_no": "T1", "transaction_type": "付款",
        "transaction_time": "2026-05-01T10:00:00+08:00", "amount": "-100", "balance": "900",
        "reconciliation_type": "pending_review"}, **overrides)


def cash_date_evidence():
    from app.services.unified_finance_source import _digest
    rows = [{"flow_id": 1, "account": "爱群号", "transaction_no": "original-tx-1",
             "transaction_type": "支出", "expected_amount_cents": -10000, "expected_balance_cents": 90000,
             "transaction_time": "2026-04-30T16:42:59+08:00",
             "source": {"document_id": "legacy", "sheet": "9c", "row": 3,
                        "time_cell": "A3", "transaction_no_cell": "B3", "amount_cell": "F3", "balance_cell": "H3",
                        "original_transaction_no": "original-tx-1", "original_transaction_type": "支出",
                        "original_amount": "100.00", "original_balance": "900.00",
                        "original_transaction_time": "2026-04-30 16:42:59"}}]
    return {"schema": "alipay-transaction-date-evidence.v1", "currency": "CNY",
            "source_documents": [{"document_id": "legacy", "sha256": "a" * 64, "account": "爱群号",
                                  "sheet": "9c", "currency": "CNY", "provenance": "legacy_migration_workbook"}],
            "rows": rows, "rows_sha256": _digest(rows)}


def undated_evidence_flow(**kwargs):
    row = flow(account="爱群号", transaction_no="original-tx-1", transaction_type="支出", transaction_time=None)
    row.update(kwargs)
    return row


def test_original_workbook_date_recovery_only_changes_normalized_fact():
    raw = make_source(alipay_flows=[undated_evidence_flow()])
    evidence = cash_date_evidence()
    original, original_evidence = deepcopy(raw), deepcopy(evidence)
    before = build_snapshot(source=raw)
    after = build_snapshot(source=raw, date_evidence=evidence)
    event = after["normalized"]["cash_events"][0]
    assert raw == original and evidence == original_evidence
    assert after["tables"]["alipay_flows"][0]["transaction_time"] is None
    assert event["date"] == "2026-04-30" and event["amount_cents"] == -10000
    assert event["date_basis"]["document_sha256"] == "a" * 64
    assert event["date_basis"]["original_erp_transaction_time"] is None
    assert after["normalized"]["source_coverage"][1]["verified_date_recovery_count"] == 1
    assert after["scope"]["undated_cash_count"] == 0
    assert before["financial_source_version"] != after["financial_source_version"]
    assert after == build_snapshot(source=after)


@pytest.mark.parametrize("change", [{"amount": "-101"}, {"balance": "899"}, {"account": "企业号"},
                                    {"transaction_type": "收入"}, {"transaction_no": "different"}])
def test_changed_original_cash_anchor_never_receives_old_date(change):
    raw = make_source(alipay_flows=[undated_evidence_flow(**change)])
    n = build_snapshot(source=raw, date_evidence=cash_date_evidence())["normalized"]
    assert n["cash_events"] == []
    assert any(g["code"] == "cash_date_evidence_stale" and g["blocking"] for g in n["gaps"])


def test_date_recovery_requires_unique_source_cash_and_unique_workbook_row():
    from app.services.unified_finance_source import _digest
    raw = make_source(alipay_flows=[undated_evidence_flow(), undated_evidence_flow(id=2)])
    n = build_snapshot(source=raw, date_evidence=cash_date_evidence())["normalized"]
    assert n["cash_events"] == []
    evidence = cash_date_evidence()
    evidence["rows"].append(deepcopy(evidence["rows"][0]))
    evidence["rows"][1]["flow_id"] = 2
    evidence["rows_sha256"] = _digest(evidence["rows"])
    with pytest.raises(ValueError, match="duplicate_or_identity"):
        build_snapshot(source=raw, date_evidence=evidence)


@pytest.mark.parametrize("bad", ["currency", "hash", "date", "source_amount", "source_id", "source_direction"])
def test_date_contract_rejects_changed_currency_hash_date_amount_and_identity(bad):
    from app.services.unified_finance_source import _digest
    evidence = cash_date_evidence()
    if bad == "currency": evidence["currency"] = "USD"
    elif bad == "hash": evidence["rows_sha256"] = "b" * 64
    elif bad == "date": evidence["rows"][0]["transaction_time"] = "2026-05-01T00:00:00+08:00"
    elif bad == "source_amount": evidence["rows"][0]["source"]["original_amount"] = "999"
    elif bad == "source_id": evidence["rows"][0]["source"]["original_transaction_no"] = "other"
    elif bad == "source_direction": evidence["rows"][0]["source"]["original_transaction_type"] = "收入"
    if bad != "hash": evidence["rows_sha256"] = _digest(evidence["rows"])
    with pytest.raises(ValueError, match="invalid_cash_date_evidence"):
        build_snapshot(source=make_source(alipay_flows=[undated_evidence_flow()]), date_evidence=evidence)


def test_existing_actual_date_is_preserved_and_conflict_is_visible():
    raw = make_source(alipay_flows=[undated_evidence_flow(transaction_time="2026-05-02T01:00:00+08:00")])
    n = build_snapshot(source=raw, date_evidence=cash_date_evidence())["normalized"]
    assert n["cash_events"][0]["date"] == "2026-05-02"
    assert "date_basis" not in n["cash_events"][0]
    assert any(g["code"] == "cash_date_evidence_conflict" and g["blocking"] for g in n["gaps"])


def test_verified_future_date_is_not_moved_to_report_cutoff():
    after = build_snapshot(source=make_source(alipay_flows=[undated_evidence_flow()]),
                           date_evidence=cash_date_evidence(), as_of="2026-04-01")
    assert after["normalized"]["cash_events"] == []
    assert after["normalized"]["source_coverage"][1]["counts"] == {"after_cutoff": 1}


def test_original_china_midnight_is_not_shifted_into_previous_month_by_utc():
    from app.services.unified_finance_source import _digest
    evidence = cash_date_evidence()
    evidence["rows"][0]["source"]["original_transaction_time"] = "2026-05-01 00:30:00"
    evidence["rows"][0]["transaction_time"] = "2026-04-30T16:30:00+00:00"
    evidence["rows_sha256"] = _digest(evidence["rows"])
    raw = make_source(alipay_flows=[undated_evidence_flow()])
    april = build_snapshot(source=raw, date_evidence=evidence, as_of="2026-04-30")
    assert april["normalized"]["cash_events"] == []
    assert april["normalized"]["source_coverage"][1]["counts"] == {"after_cutoff": 1}
    may = build_snapshot(source=raw, date_evidence=evidence, as_of="2026-05-01")
    event = may["normalized"]["cash_events"][0]
    assert event["date"] == "2026-05-01"
    assert event["date_basis"]["transaction_time"] == "2026-05-01T00:30:00+08:00"
    raw["tables"]["alipay_flows"][0]["transaction_time"] = "2026-05-01T00:30:00+08:00"
    native = build_snapshot(source=raw, date_evidence=evidence, as_of="2026-05-01")
    assert not any(g["code"] == "cash_date_evidence_conflict" for g in native["normalized"]["gaps"])


def test_source_is_immutable_and_all_published_cash_is_fen():
    raw = make_source(orders=[order()], alipay_flows=[flow()])
    before = deepcopy(raw)
    snapshot = build_snapshot(source=raw)
    assert raw == before
    assert snapshot["business_writes"] is False
    assert snapshot["normalized"]["cash_events"][0]["amount_cents"] == -10000
    from app.services.unified_finance_calculation_center import VERSION
    assert snapshot["formula_version"] == VERSION


def test_financial_fingerprint_ignores_task_status_but_binds_original_amounts():
    raw = make_source(orders=[order()], scheduled_job_runs=[{"id": 1}])
    first = build_snapshot(source=raw)
    raw["tables"]["scheduled_job_runs"].append({"id": 2})
    second = build_snapshot(source=raw)
    assert first["source_version"] != second["source_version"]
    assert first["financial_source_version"] == second["financial_source_version"]
    raw["tables"]["orders"][0]["paid_amount"] = "1001"
    assert build_snapshot(source=raw)["financial_source_version"] != second["financial_source_version"]


def test_explicit_invalid_date_cannot_silently_use_snapshot_date():
    with pytest.raises(ValueError, match="cutoff"):
        build_snapshot(source=make_source(), as_of="not-a-date")


def test_conflicting_supplement_table_is_rejected():
    with pytest.raises(ValueError, match="conflicting"):
        build_snapshot(source=make_source(orders=[order()]), supplements={"tables": {"orders": [order(paid_amount="5")]}})


def test_repeat_invoice_total_is_counted_once_and_missing_line_is_not_zero():
    purchases = [{"id": i, "source_file_id": 27, "amount": str(value), "total_amount": "129.90",
                  "purchase_date": "2026-05-01", "payment_status": "unpaid"}
                 for i, value in enumerate([20, 30, 40, 39.9], 1)]
    purchases.append({"id": 5, "source_file_id": 31, "amount": None, "total_amount": None, "payment_status": "unpaid"})
    n = build_snapshot(source=make_source(part_purchases=purchases))["normalized"]
    first = n["purchase_headers"][0]
    assert first["amount_cents"] == 12990
    assert first["known_line_sum_cents"] == 12990
    assert first["line_count"] == 4
    assert n["purchase_lines"][-1]["amount_cents"] is None
    assert all(p["paid_cents"] is None for p in n["payables"])


def test_repaired_purchase_line_totals_are_added_once():
    purchases = [{"id": i, "source_file_id": 1, "amount": str(value), "total_amount": str(value)}
                 for i, value in enumerate([20, 30, 40], 1)]
    n = build_snapshot(source=make_source(part_purchases=purchases))["normalized"]
    assert n["purchase_headers"][0]["amount_cents"] == 9000
    assert n["purchase_headers"][0]["amount_basis"] == "line_totals"


def test_whole_estimate_and_components_are_not_added_twice():
    n = build_snapshot(source=make_source(orders=[order(est_install=None)]))["normalized"]
    physical = [c for c in n["components"] if c["category"] not in {"tax", "platform"}]
    assert len(physical) == 1
    assert physical[0]["estimate_cents"] == 20000
    assert physical[0]["category"] == "unallocated_product_cost"


def test_confirmed_wood_requires_full_quantity_coverage():
    raw = make_source(orders=[order(qty=2, actual_cost="100")], factory_orders=[
        {"id": 1, "platform_order_no": "O1", "qty": 1, "factory_bill_amount": "100"}])
    n = build_snapshot(source=raw)["normalized"]
    wood = next(c for c in n["components"] if c["category"] == "wood")
    assert wood["actuals"] == []
    raw["tables"]["factory_orders"][0]["qty"] = 2
    wood = next(c for c in build_snapshot(source=raw)["normalized"]["components"] if c["category"] == "wood")
    assert wood["actuals"][0]["amount_cents"] == 10000


def test_manual_flags_and_notes_do_not_leak_to_public_sources():
    raw = make_source(orders=[order(actual_parts="522.80", parts_override={"parts_total_confirmed": True,
        "3M胶": "9.30", "静音棉": "3.50", "confirmed_rock_slab_cost": "510",
        "factory_aftersales_deduction_excluded": 100, "note": "private customer 13812345678"},
        customer_name="private customer", customer_phone="13812345678", remark="private customer")])
    s = build_snapshot(source=raw)
    public = json.dumps({"n": s["normalized"], "d": s["source_datasets"]}, ensure_ascii=False)
    assert "private customer" not in public and "13812345678" not in public
    parts = next(c for c in s["normalized"]["components"] if c["category"] == "parts")
    assert parts["actuals"][0]["amount_cents"] == 52280


def test_cash_duplicate_not_extra_cost_and_date_not_part_of_known_balance_identity():
    n = build_snapshot(source=make_source(alipay_flows=[flow(), flow(id=2, transaction_time="2026-05-01T10:01:00+08:00")]))["normalized"]
    assert len(n["cash_events"]) == 1
    assert len(n["components"]) == 1
    assert n["components"][0]["estimate_cents"] == 10000
    assert len(n["payments"]) == 1


def test_undated_balance_does_not_become_today_and_account_number_not_published():
    s = build_snapshot(source=make_source(account_balances=[{"id": 1, "account_name": "主力号",
        "closing_balance": "500", "period_year": 2026, "period_month": 12,
        "updated_at": "2026-12-02", "account_no": "SECRET-ACCOUNT"}]))
    assert s['normalized']['accounts'][0]['balance_cents'] == 50000
    assert s['normalized']['accounts'][0]['as_of'] is None
    assert s['normalized']['accounts'][0]['available_cents'] is None
    assert s["normalized"]["balance_sources"][0]["as_of"] is None
    assert "SECRET-ACCOUNT" not in json.dumps(s)


def test_yearly_fixed_cost_and_salary_start_keep_full_period():
    raw = make_source(staff_salaries=[{"id": 1, "monthly_cost": "5000", "active_from": "2026-04-01"}])
    raw["settings"] = [{"key": "fin_fixed_cost_items", "value_plain": '[{"name":"房租","amount":40000,"period":"yearly"}]'}]
    n = build_snapshot(source=raw)["normalized"]
    assert n["fixed_expenses"][0]["frequency"] == "total"
    assert n["fixed_expenses"][0]["amount_cents"] == 4000000
    assert n["fixed_expenses"][1]["start_month"] == "2026-04"


def test_budget_deducts_cash_once_and_is_not_an_extra_payment():
    n = build_snapshot(source=make_source(alipay_flows=[flow(account="企业号", reconciliation_type="aftersales",
         remark="商家权益红包—预算追加")]))["normalized"]
    assert len(n["budgets"]) == 1
    assert n["budgets"][0]["fund_cash_event_ids"] == ["alipay:1"]
    assert n["payments"] == []
    assert n["components"] == []
    gap = next(g for g in n["gaps"] if g["code"] == "voucher_use_unverified")
    assert gap["component_id"] == "budget:voucher-budget:1:reserve"


def test_daily_record_and_same_classified_flow_are_one_cost():
    n = build_snapshot(source=make_source(alipay_flows=[flow(reconciliation_type="ai_software")],
        daily_operations=[{"id": 1, "record_date": "2026-05-01", "amount": "100", "category": "AI与软件",
                           "alipay_flow_no": "T1", "payment_account": "主力号"}]))["normalized"]
    assert len(n["components"]) == 1
    assert n["components"][0]["category"] == "AI与软件"
    assert len(n["allocations"]) == 1


def test_promotion_topup_is_not_consumption_twice():
    n = build_snapshot(source=make_source(promotion_flows=[
        {"id": 1, "transaction_date": "2026-05-01", "flow_type": "充值", "amount": "100"},
        {"id": 2, "transaction_date": "2026-05-01", "flow_type": "支出", "amount": "50"}],
        alipay_flows=[flow(reconciliation_type="promotion")]))["normalized"]
    assert sum(c["estimate_cents"] for c in n["components"]) == 5000


def test_transfer_pair_is_by_real_identity_and_has_no_expense():
    n = build_snapshot(source=make_source(alipay_flows=[flow(reconciliation_type="internal_transfer"),
        flow(id=2, account="企业号", amount="100", reconciliation_type="internal_transfer")]))["normalized"]
    assert n["components"] == [] and n["payments"] == []
    assert n["cash_events"][0]["transfer_id"] == n["cash_events"][1]["transfer_id"]


def test_confirmed_install_payment_replaces_same_cash_generic_reserve():
    raw = make_source(orders=[order(est_install="100")], alipay_flows=[flow()],
        daily_operations=[{"id": 1, "record_date": "2026-05-01", "amount": "100", "category": "服务费", "alipay_flow_no": "T1"}],
        after_sales_payment_links=[{"id": 1, "status": "confirmed", "order_id": 1, "alipay_flow_id": 1,
            "allocated_amount": "100", "accounting_target": "order_install", "category": "onsite_service"}])
    n = build_snapshot(source=raw)["normalized"]
    assert not any(c["category"] == "待核杂费" for c in n["components"])
    assert len(n["allocations"]) == 1
    assert n["allocations"][0]["component_id"] == "order:O1:install"


def test_sql_source_uses_no_dml_and_never_autoflushes_dirty_session(db_session):
    from app.models.settings import SystemSetting
    statements = []
    def collect(_conn, _cursor, statement, _params, _ctx, _many):
        statements.append(statement.strip().split()[0].upper())
    event.listen(db_session.get_bind(), "before_cursor_execute", collect)
    try:
        result = snapshot_from_session(db_session)
        assert "orders" in result["tables"]
        assert not {"INSERT", "UPDATE", "DELETE", "REPLACE", "ALTER", "CREATE"}.intersection(statements)
        pending = SystemSetting(key="pending-finance-test", value_plain="1", is_secret=False)
        db_session.add(pending)
        with pytest.raises(ValueError, match="clean read-only"):
            snapshot_from_session(db_session)
        assert pending in db_session.new
        assert "INSERT" not in statements
    finally:
        event.remove(db_session.get_bind(), "before_cursor_execute", collect)


def test_socket_explicit_eight_yuan_freight_is_separate_from_parts():
    n = build_snapshot(source=make_source(orders=[order(parts_override={"socket_addon_confirmed": True,
        "socket_qty": 2, "parts_unit_cost": 55, "freight_per_order": 8})]))["normalized"]
    physical = {r["category"]: r for r in n["components"] if r["category"] not in {"platform", "tax"}}
    assert physical["parts"]["estimate_cents"] == 11000
    assert physical["logistics"]["estimate_cents"] == 800
    assert not any(g["code"] == "missing_cost_basis" for g in n["gaps"])


def test_normal_order_uses_historical_product_operands_not_old_order_total():
    n = build_snapshot(source=make_source(orders=[order()], pricing_sku_version=[{
        "id": 1, "sku_code": "SKU1", "period_start": "2026-01-01", "period_end": "2026-06-01",
        "wood_cost": "200", "external_parts_cost": "25", "packaging_cost": "15", "logistics_cost": "35",
        "install_cost": "45", "physical_cost": "320"}]))["normalized"]
    wood = next(c for c in n["components"] if c["category"] == "wood")
    assert wood["estimate_cents"] == 20000
    assert wood["source_basis"]["stored_estimate_cents"] == 10000
    assert wood["source_basis"]["estimate_formula_id"] == "price:O1:wood"
    assert next(f for f in n["price_formula_rows"] if f["id"] == "price:O1:physical")["amount_cents"] == 32000


def test_unknown_service_allocation_reserves_real_payment_without_deducting_cash_again():
    from app.services.unified_finance_engine import calculate
    s = build_snapshot(source=make_source(alipay_flows=[flow(reconciliation_type="logistics")]))
    n = s["normalized"]
    assert not n['components']
    r = calculate(s)
    assert not r['datasets']['obligations']
    assert r['datasets']['pending_clearings'][0]['pending_cents'] == 10000
    assert not r['can_publish']


def test_salary_archive_does_not_invent_previous_years_unpaid_wages():
    n = build_snapshot(source=make_source(staff_salaries=[
        {"id": 1, "monthly_cost": "5000", "active_from": "2020-01-01"}]))["normalized"]
    assert n["fixed_expenses"][0]["start_month"] == "2026-01"


def test_internal_transfer_pairs_when_enterprise_side_has_no_legacy_category():
    n = build_snapshot(source=make_source(alipay_flows=[flow(account="企业号", reconciliation_type=None),
        flow(id=2, account="主力号", amount="100", reconciliation_type="internal_transfer")]))["normalized"]
    assert all(e["kind"] == "internal_transfer" for e in n["cash_events"])
    assert len({e["transfer_id"] for e in n["cash_events"]}) == 1
    assert n["components"] == []


def test_explicit_settlement_receipt_and_service_fee_do_not_double_mirrored_alipay():
    from app.services.unified_finance_engine import calculate
    s = build_snapshot(source=make_source(orders=[order()], alipay_flows=[flow(account="企业号", amount="1000",
        reconciliation_type="customer_payment", platform_order_no="O1")], order_settlements=[
        {"id": 1, "pay_no": "S1", "order_no": "O1", "source": "alipay", "settle_time": "2026-05-02",
         "income": "1000", "expense": "0", "entry_type": "交易付款", "description": "货款收款"},
        {"id": 2, "pay_no": "S2", "order_no": "O1", "source": "alipay", "settle_time": "2026-05-02",
         "income": "0", "expense": "6", "entry_type": "交易分账", "description": "软件服务费-基础"}]))
    received = s["normalized"]["receivables"][0]
    assert received["received_cents"] == 99400
    assert received["settlement_fee_cents"] == 600
    r = calculate(s)
    assert r["datasets"]["receivables"][0]["receivable_cents"] == 0
    platform = next(c for c in r["datasets"]["components"] if c["category"] == "platform")
    assert platform["cost_cents"] == 2600  # 2% remains reserved until covered.
    assert platform["paid_cents"] == 600
    assert platform["outstanding_cents"] == 2000


def test_coupon_advance_clawback_is_not_reclassified_as_service_fee():
    n = build_snapshot(source=make_source(orders=[order()], order_settlements=[
        {"id": 1, "pay_no": "S1", "order_no": "O1", "source": "alipay", "settle_time": "2026-05-02",
         "income": "1000", "expense": "0", "entry_type": "交易付款"},
        {"id": 2, "pay_no": "S2", "order_no": "O1", "source": "alipay", "settle_time": "2026-05-02",
         "income": "0", "expense": "40", "entry_type": "交易分账", "description": "营销支出-消费券代付扣回"}]))["normalized"]
    receipt = n["receivables"][0]
    assert receipt["received_cents"] == 96000
    assert receipt["settlement_fee_cents"] == 0
    platform = next(c for c in n["components"] if c["category"] == "platform")
    assert platform["actuals"] == []


def test_balance_source_history_ids_are_unique_while_current_account_identity_is_stable():
    s = build_snapshot(source=make_source(account_balances=[
        {"id": i, "account_name": "主力号", "closing_balance": "500", "period_year": 2026,
         "period_month": i, "as_of_date": f"2026-{i:02d}-28"} for i in [1, 2]]))
    n = s["normalized"]
    assert len({r["id"] for r in n["balance_sources"]}) == 2
    assert n["accounts"][0]["id"] == "account:主力号"


def refunded_source(*, statement_refund=False, conflict=False):
    raw = make_source(orders=[order(paid_amount="2766.94", buyer_payable_amount="2796.94", refund_amount="2796.94")],
        alipay_flows=[
        flow(id=1,account="企业号",amount="2796.94",balance="5000",transaction_no="T1",transaction_type="交易付款",
             transaction_time="2026-05-10T02:11:09+08:00",platform_order_no="O1",reconciliation_type="customer_payment"),
        flow(id=2,account="企业号",amount="-16.78",balance="4983.22",transaction_no="T1",transaction_type="交易分账",
             transaction_time="2026-05-10T02:19:50+08:00",platform_order_no="O1",reconciliation_type="platform_fee"),
        flow(id=3,account="企业号",amount="-2796.94",balance="2186.28",transaction_no="T1",transaction_type="交易退款",
             transaction_time="2026-05-13T17:30:10+08:00",platform_order_no="O1",reconciliation_type="refund")],
        order_settlements=[
        {"id":1,"pay_no":"S1","order_no":"O1","source":"alipay","settle_time":"2026-05-10T02:11:09+08:00",
         "income":"2796.94","expense":"0","entry_type":"交易付款","description":"货款收款"},
        {"id":2,"pay_no":"S2","order_no":"O1","source":"alipay","settle_time":"2026-05-10T02:19:50+08:00",
         "income":"0","expense":"16.78","entry_type":"交易分账","description":"软件服务费-基础"}])
    if statement_refund:
        raw["tables"]["order_settlements"].append({"id":3,"pay_no":"S3","order_no":"O1","source":"alipay",
            "settle_time":"2026-05-13T17:30:10+08:00" if not conflict else "2026-05-14T17:30:10+08:00",
            "income":"0","expense":"2796.94","entry_type":"交易退款"})
    return raw


@pytest.mark.parametrize("statement_refund", [True, False])
def test_actual_full_refund_proves_gross_and_missing_statement_refund_is_added_once(statement_refund):
    raw = refunded_source(statement_refund=statement_refund)
    before = deepcopy(raw)
    s = build_snapshot(source=raw)
    n = s["normalized"]
    assert raw == before
    assert n["orders"][0]["gross_cents"] == 279694
    assert n["orders"][0]["gross_evidence"]["stored_paid_cents"] == 276694
    assert n["receivables"][0]["received_cents"] == -1678
    assert n["receivables"][0]["settlement_fee_cents"] == 1678
    assert not any(g["code"] == "refund_exceeds_receipt" for g in n["gaps"])
    assert len(n["refunds"]) == 1 and n["refunds"][0]["amount_cents"] == 279694


def test_payable_and_refund_alone_never_increase_revenue():
    raw = refunded_source()
    raw["tables"]["alipay_flows"] = []
    n = build_snapshot(source=raw)["normalized"]
    assert n["orders"][0]["gross_cents"] == 276694
    assert any(g["code"] == "refund_exceeds_receipt" for g in n["gaps"])


def test_ambiguous_refund_overlap_is_not_summed_or_declared_received():
    n = build_snapshot(source=refunded_source(statement_refund=True, conflict=True))["normalized"]
    assert n["receivables"][0]["received_cents"] is None
    assert n["receivables"][0]["observed_net_receipt_cents"] == -1678
    assert any(g["code"] == "refund_source_overlap_unverified" for g in n["gaps"])


def test_coupon_advance_prevents_automatic_gross_override():
    raw = refunded_source()
    raw["tables"]["alipay_flows"][1]["remark"] = "消费券代付资金扣回"
    n = build_snapshot(source=raw)["normalized"]
    assert n["orders"][0]["gross_cents"] == 276694


@pytest.mark.parametrize("oid,gross,customer_refund,fee,coupon,coupon_return", [
    ("3309482280902221056", "2708.16", "154.25", "16.25", "398.52", "22.70"),
    ("3312219648672006758", "2628.17", "2628.17", "15.77", "147.20", "147.20"),
    ("3316400114216008964", "5940.00", "5940.00", "35.64", "400.00", "400.00"),
    ("3316586666004129977", "2765.31", "2765.31", "16.59", "413.77", "413.77"),
    ("3316821997089018974", "1046.02", "20.31", "6.28", "102.20", "1.98"),
    ("3317050128084058862", "2992.00", "94.00", "17.95", "150.00", "4.71"),
    ("5115065294054001933", "2837.75", "2810.00", "17.03", "280.90", "278.73"),
    ("5119330752277027446", "5448.37", "200.00", "32.69", "650.00", "23.86"),
    ("5120557453240018336", "5891.98", "20.00", "35.35", "750.00", "2.55"),
    ("5127471218012011001", "1320.00", "251.00", "7.92", "60.00", "11.41"),
    ("5127718500003107444", "2992.00", "269.00", "17.95", "150.00", "13.49"),
    ("5127805009774066901", "2992.00", "203.00", "17.95", "299.17", "20.30"),
])
def test_twelve_real_coupon_returns_are_not_customer_refund_mirrors(oid,gross,customer_refund,fee,coupon,coupon_return):
    from decimal import Decimal
    from app.services.unified_finance_pricing import money_cents
    raw = make_source(orders=[order(order_no=oid,paid_amount=gross,refund_amount=customer_refund)],
        alipay_flows=[flow(account="企业号",amount="-"+customer_refund,transaction_type="交易退款",
             platform_order_no=oid,reconciliation_type="refund")], order_settlements=[
        {"id":1,"pay_no":"S1","order_no":oid,"settle_time":"2026-05-01","income":gross,"expense":"0","entry_type":"交易付款"},
        {"id":2,"pay_no":"S2","order_no":oid,"settle_time":"2026-05-01","income":"0","expense":fee,"description":"软件服务费-基础"},
        {"id":3,"pay_no":"S3","order_no":oid,"settle_time":"2026-05-01","income":"0","expense":coupon,"description":"营销支出-消费券代付扣回"},
        {"id":4,"pay_no":"S4","order_no":oid,"settle_time":"2026-05-02","income":coupon_return,"expense":"0",
         "entry_type":"交易分账","description":"营销支出-消费券代付扣回","remark":"消费券代付资金扣回（退款）"}])
    n = build_snapshot(source=raw)["normalized"]
    expected = Decimal(gross)-Decimal(customer_refund)-Decimal(fee)-Decimal(coupon)+Decimal(coupon_return)
    assert n["receivables"][0]["received_cents"] == money_cents(expected)
    assert n["receivables"][0]["settlement_fee_cents"] == money_cents(fee)
    assert not any(g["code"] == "refund_source_overlap_unverified" for g in n["gaps"])


@pytest.mark.parametrize("related,remark,order_refund,expected", [
    ("T200P5115065294054001933", "保证金退款-2026050923001174211405350124-T200P5115065294054001933", "2818.25", 30),
    (None, "保证金退款-2026050923001174211405350124", "2818.25", 855),
    ("T200P5115065294054001933", "内部转账资金划转", "2818.25", 855),
    ("T200P5115065294054001933", "消费券保证金退款-T200P5115065294054001933", "2818.25", 855),
    ("T200P5115065294054001933", "保证金退款-T200P5115065294054001933", "2818.24", 855),
])
def test_guarantee_refund_requires_official_order_and_total_cross_evidence(related,remark,order_refund,expected):
    oid = "5115065294054001933"
    raw = make_source(orders=[order(order_no=oid,paid_amount="2837.75",refund_amount=order_refund)],
        alipay_flows=[
            flow(id=1,account="企业号",amount="-300",balance="10000",transaction_type="交易退款",platform_order_no=oid,reconciliation_type="refund"),
            flow(id=2,account="企业号",amount="-2510",balance="7000",transaction_type="交易退款",platform_order_no=oid,reconciliation_type="refund"),
            flow(id=3,account="企业号",amount="-8.25",balance="6991.75",transaction_type="其它",platform_order_no=oid,
                 reconciliation_type="refund",related_order_no=related,remark=remark)], order_settlements=[
            {"id":1,"pay_no":"S1","order_no":oid,"settle_time":"2026-05-01","income":"2837.75","expense":"0","entry_type":"交易付款"},
            {"id":2,"pay_no":"S2","order_no":oid,"settle_time":"2026-05-01","income":"0","expense":"17.03","description":"软件服务费-基础"},
            {"id":3,"pay_no":"S3","order_no":oid,"settle_time":"2026-05-01","income":"0","expense":"280.90","description":"消费券代付资金扣回"},
            {"id":4,"pay_no":"S4","order_no":oid,"settle_time":"2026-05-02","income":"278.73","expense":"0","description":"消费券代付资金扣回（退款）"}])
    n = build_snapshot(source=raw)["normalized"]
    # 2837.75 - 2818.25 - 17.03 - 280.90 + 278.73 = 0.30.
    assert n["receivables"][0]["received_cents"] == expected


def fixed_source(amount=40000):
    raw=make_source()
    raw['settings']=[{'key':'fin_fixed_cost_items','value_plain':json.dumps([
        {'name':'房租','amount':amount,'period':'yearly','active':True}],ensure_ascii=False)}]
    return raw


def test_previous_year_orders_cash_and_unpaid_purchases_are_retained_for_funds():
    from app.services.unified_finance_engine import calculate
    raw=make_source(orders=[order(order_no='OLD',order_date='2025-12-10'),order(order_no='NOW')],
        alipay_flows=[flow(transaction_time='2025-12-20',amount='-100'),flow(id=2,transaction_time='2026-05-01',transaction_no='T2')],
        part_purchases=[{'id':1,'purchase_date':'2025-12-11','amount':'30','total_amount':'30','payment_status':'unpaid'}])
    s=build_snapshot(source=raw,year=2026)
    assert {o['id'] for o in s['normalized']['orders']}=={'OLD','NOW'}
    assert len(s['normalized']['cash_events'])==2
    assert s['normalized']['payables'][0]['date']=='2025-12-11'
    result=calculate(s)
    assert result['totals']['revenue_cents']==100000
    assert next(r for r in result['datasets']['historical_months'] if r['month']=='2025-12')['revenue_cents']==100000
    assert all(row['month'].startswith('2026-') for row in result['datasets']['months'])
    assert s['scope']['history_mode']=='all_available_dated_facts'


def test_next_year_selection_retains_old_order_and_no_future_facts():
    raw=make_source(orders=[order(order_no='OLD'),order(order_no='FUTURE',order_date='2027-04-01')],
        alipay_flows=[flow(),flow(id=2,transaction_no='FUTURE',transaction_time='2027-04-01')],
        part_purchases=[{'id':1,'purchase_date':'2027-04-01','amount':'30','total_amount':'30','payment_status':'unpaid'}])
    s=build_snapshot(source=raw,year=2027,as_of='2027-03-01',financial_history_start_year=2026)
    assert [o['id'] for o in s['normalized']['orders']]==['OLD']
    assert len(s['normalized']['cash_events'])==1 and s['normalized']['purchase_headers']==[]
    assert s['months']==['2027-01','2027-02','2027-03']


def test_late_arriving_old_invoice_keeps_original_month_and_does_not_change_current_profit():
    from app.services.unified_finance_engine import calculate
    raw=make_source(orders=[order()],daily_operations=[{'id':1,'record_date':'2025-12-10','created_at':'2026-12-01',
        'amount':'100','category':'AI与软件'}])
    result=calculate(build_snapshot(source=raw,year=2026))
    old=next(r for r in result['datasets']['historical_months'] if r['month']=='2025-12')
    assert old['cost_cents']==10000
    assert result['totals']['cost_cents']==24600


def test_saved_fixed_contract_continues_across_year_without_rewriting_old_rates():
    from app.services.unified_finance_engine import calculate
    first=build_snapshot(source=fixed_source(),as_of='2026-12-03',year=2026,financial_history_start_year=2026)
    rules=deepcopy(first['fixed_cost_rules'])
    changed=fixed_source(50000)
    current=build_snapshot(source=changed,as_of='2027-03-31',year=2027,fixed_cost_rules=rules)
    assert current['fixed_cost_rules']==rules
    assert {f['amount_cents'] for f in current['normalized']['fixed_expenses']}=={4000000}
    assert len(current['normalized']['fixed_expenses'])==2
    assert any(g['code']=='fixed_cost_configuration_changed' for g in current['normalized']['gaps'])
    result=calculate(current)
    assert result['totals']['cost_cents']==999999
    assert sum(r['cost_cents'] for r in result['datasets']['historical_months'] if r['month'].startswith('2026'))==4000000
    assert all(c['month']<='2027-03' for c in result['datasets']['components'])


def test_future_report_has_no_profit_but_keeps_history_obligations_and_salary_start():
    from app.services.unified_finance_engine import calculate
    raw=fixed_source();raw['tables']['staff_salaries']=[{'id':1,'monthly_cost':'5000','active_from':'2020-01-01'}]
    seed=build_snapshot(source=raw,as_of='2026-12-03',financial_history_start_year=2026)
    future=build_snapshot(source=raw,as_of='2026-12-03',year=2027,fixed_cost_rules=seed['fixed_cost_rules'])
    assert future['months']==[]
    salary=next(f for f in future['normalized']['fixed_expenses'] if f['id']=='salary:1')
    assert salary['start_month']=='2026-01' and salary['end_month']=='2026-12'
    result=calculate(future)
    assert result['totals']['cost_cents']==0 and result['datasets']['months']==[]
    assert result['datasets']['components'] and all(c['month'].startswith('2026') for c in result['datasets']['components'])


def test_explicit_nonoverlapping_rule_version_preserves_old_effective_months():
    from app.services.unified_finance_engine import calculate
    seed=build_snapshot(source=fixed_source(),financial_history_start_year=2026)
    current_config=fixed_source(48000)
    new_fingerprint=build_snapshot(source=current_config,financial_history_start_year=2026)['fixed_cost_rules']['configuration_fingerprint']
    rules=deepcopy(seed['fixed_cost_rules']);rules.pop('rules_version')
    rules['configuration_fingerprint']=new_fingerprint
    rules['rules'][0]['effective_until']='2027-06'
    rules['rules'].append({**rules['rules'][0],'id':'fixed-rule:0-v2','amount_cents':4800000,'effective_from':'2027-07','effective_until':None})
    result=calculate(build_snapshot(source=current_config,year=2027,as_of='2027-12-31',fixed_cost_rules=rules))
    months={r['month']:r for r in result['datasets']['historical_months']}
    assert months['2026-12']['cost_cents']==333337
    assert months['2027-06']['cost_cents']==333333
    assert months['2027-07']['cost_cents']==400000


@pytest.mark.parametrize('mutation,error', [
    (lambda r:r.update(schema='unknown'),'schema'),
    (lambda r:r['rules'][0].update(amount_cents=True),'amount'),
    (lambda r:r['rules'][0].update(effective_from='2025-01'),'before_verified_history'),
    (lambda r:r['rules'].append({**r['rules'][0],'id':'overlap'}),'overlapping'),
    (lambda r:r.update(rules_version='tampered'),'version_mismatch'),
])
def test_fixed_rule_inputs_reject_ambiguous_or_tampered_versions(mutation,error):
    rules=build_snapshot(source=fixed_source())['fixed_cost_rules'];mutation(rules)
    with pytest.raises(ValueError,match=error):build_snapshot(source=fixed_source(),fixed_cost_rules=rules)


def test_undated_cash_is_explicit_unplaced_money_and_not_zero_or_invented_current_year():
    s=build_snapshot(source=make_source(alipay_flows=[flow(transaction_time=None)]))
    assert s['normalized']['cash_events']==[]
    coverage=next(r for r in s['normalized']['source_coverage'] if r['id']=='cash_events')
    assert coverage['counts']['missing_transaction_date']==1
    assert coverage['undated_known_outflow_cents']==10000 and not coverage['undated_is_zero']
    assert s['scope']['undated_cash_count']==1
    assert any(g['code']=='undated_cash_events' and g['blocking'] for g in s['normalized']['gaps'])


def test_old_customer_cash_without_order_is_kept_and_marks_historical_revenue_unverified():
    from app.services.unified_finance_engine import calculate
    raw=make_source(alipay_flows=[flow(account='企业号',transaction_time='2025-12-03',amount='100',
        platform_order_no='1234567890123456789',reconciliation_type='customer_payment')])
    s=build_snapshot(source=raw,year=2026)
    assert s['normalized']['cash_events'][0]['amount_cents']==10000
    assert any(g['code']=='unmatched_cash_order' and g['month']=='2025-12' for g in s['normalized']['gaps'])
    result=calculate(s)
    assert next(r for r in result['datasets']['historical_months'] if r['month']=='2025-12')['revenue_cents'] is None
    assert result['totals']['revenue_cents']==0


def test_historical_closing_balance_never_becomes_invented_year_opening():
    raw=make_source(account_balances=[{'id':1,'account_name':'企业号','closing_balance':'1000',
         'period_year':2025,'period_month':12,'as_of_date':'2025-12-15'}],
         alipay_flows=[flow(account='企业号',transaction_time='2026-01-03')])
    s=build_snapshot(source=raw)
    account=s['normalized']['accounts'][0]
    assert account['as_of']=='2025-12-15' and 'opening_cents' not in account and 'opening_date' not in account
    assert any(g['code']=='stale_account_balance' for g in s['normalized']['gaps'])

@pytest.mark.parametrize("reason", ["refund_in", "internal_transfer", "platform_fee", "customer_payment", "wrong_order", "two_owners"])
def test_receivable_does_not_count_unrelated_credit(reason):
    original = order(order_no="1234567890123456789", alipay_flow_no="T1")
    orders = [original]
    kind = reason
    data = {}
    if reason == "wrong_order":
        kind = "customer_payment"
        data["related_order_no"] = "T200P 2345678901234567890"
    if reason == "two_owners":
        kind = "customer_payment"
        orders.append(order(id=2, order_no="2345678901234567890", alipay_flow_no="T1"))
    payment = flow(amount="1000", reconciliation_type=kind, transaction_type="交易收款", **data)
    view = build_snapshot(source=make_source(orders=orders, alipay_flows=[payment]))["normalized"]
    assert len(view["receivables"]) == len(orders)
    for row in view["receivables"]:
        assert row["received_cents"] == (100000 if reason == "customer_payment" else None)


@pytest.mark.parametrize("entry,desc", [("交易分账", "退回"), ("收入", "支付手续费"), ("交易退款", "")])
def test_credit_without_trade_payment_cannot_close_sale(entry, desc):
    raw = make_source(orders=[order()], order_settlements=[
        {"id":1,"pay_no":"S1","order_no":"O1","settle_time":"2026-05-01","income":"1",
         "expense":"0","entry_type":entry,"description":desc}])
    assert build_snapshot(source=raw)["normalized"]["receivables"][0]["received_cents"] is None
