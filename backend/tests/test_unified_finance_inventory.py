"""Inventory cost counterexamples; no legacy database or external writes."""
import copy
import random
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP, localcontext
from types import SimpleNamespace
from fractions import Fraction

import pytest

from app.services.unified_finance_inventory import (
    SCHEMA, POLICY_SCHEMA, EVIDENCE_SCHEMA, REQUIRED_TABLES, SCALE, TABLE,
    normalize_inventory, calculate_inventory, derive_policy, digest, units,
    build_inventory_rows, expected_inventory_values, install_inventory_formulas,
    apply_inventory_coverage,
)


def policy(method="moving_average"):
    return {"schema": POLICY_SCHEMA, "version": "locked-1", "locked": True, "groups": [
        {"id": "g", "kind": "part", "warehouse": "w", "code": "AC1", "spec": "10mm",
         "unit": "件", "method": method, "evidence": {"approval": "original specification"}}]}


def purchase(identity="p1", qty=10, amount=1000):
    return {"id": identity, "source_id": "part_purchases:" + identity, "material_code": "AC1",
        "quantity_units": qty * SCALE, "cost_versions": [{"id": identity + ":v1",
        "amount_cents": amount, "recorded_on": "2026-01-01", "evidence": {"invoice": identity}}]}


def event(identity, kind, qty, date, **kwargs):
    return {"id": identity, "kind": kind, "quantity_units": qty * SCALE, "occurred_on": date,
        "group_id": "g", "evidence": {"source": identity}, **kwargs}


def facts(*events, method="moving_average", purchases=None):
    p = policy(method)
    return {"schema": SCHEMA, "as_of": "2026-12-03", "policy": p, "groups": p["groups"],
        "purchases": purchases or [purchase()], "events": list(events), "source_positions": [],
        "purchase_allocations": [], "exceptions": [], "openings": [
            {"id": "opening", "group_id": "g", "occurred_on": "2025-12-31", "quantity": "0",
             "cost_cents": 0, "evidence": {"count": "confirmed zero opening"}}]}


def codes(result):
    return {e["code"] for e in result["exceptions"]}


def cost(result, identity):
    return next(row["cost_cents"] for row in result["order_costs"] if row["id"] == identity)


def test_moving_average_uses_real_receipt_sequence_not_latest_material_price():
    raw = facts(event("r1", "receipt", 10, "2026-01-02", purchase_id="p1"),
        event("r2", "receipt", 10, "2026-01-03", purchase_id="p2"),
        event("i1", "issue", 10, "2026-01-04", order_id="o1"),
        event("r3", "receipt", 10, "2026-01-05", purchase_id="p3"),
        event("i2", "issue", 10, "2026-01-06", order_id="o2"),
        purchases=[purchase("p1", amount=1000), purchase("p2", amount=3000), purchase("p3", amount=5000)])
    before = copy.deepcopy(raw)
    result = calculate_inventory(raw)
    assert result["can_confirm"] and raw == before
    assert cost(result, "o1") == 2000 and cost(result, "o2") == 3500
    assert result["positions"][0]["value_cents"] == 3500
    assert sum(r["net_issued_cents"] + r["remaining_value_cents"] for r in result["lots"]) == 9000


def test_specific_batch_never_selects_a_cheaper_or_newer_receipt():
    raw = facts(event("r1", "receipt", 10, "2026-01-02", purchase_id="p1"),
        event("r2", "receipt", 10, "2026-01-03", purchase_id="p2"),
        event("i", "issue", 2, "2026-01-04", order_id="o", lot_id="r2"),
        method="batch_actual", purchases=[purchase("p1", amount=1000), purchase("p2", amount=5000)])
    result = calculate_inventory(raw)
    assert cost(result, "o") == 1000 and result["positions"][0]["value_cents"] == 5000
    raw["events"][-1].pop("lot_id")
    result = calculate_inventory(raw)
    assert "inventory_specific_lot_required" in codes(result)
    assert result["positions"][0]["value_cents"] is None


def test_return_uses_original_receipt_shares_after_new_expensive_receipt():
    raw = facts(event("r1", "receipt", 10, "2026-01-02", purchase_id="p1"),
        event("i1", "issue", 6, "2026-01-03", order_id="o1"),
        event("r2", "receipt", 10, "2026-01-04", purchase_id="p2"),
        event("back", "return", 2, "2026-01-05", reverses_event_id="i1"),
        purchases=[purchase("p1", amount=1000), purchase("p2", amount=5000)])
    result = calculate_inventory(raw)
    assert cost(result, "o1") == 400
    assert next(r for r in result["events"] if r["id"] == "back")["cost_cents"] == -200
    assert result["positions"][0]["value_cents"] == 5600


def test_fractional_quantities_and_cent_return_reissue_conserve_entire_purchase():
    raw = facts(event("r", "receipt", 3, "2026-01-02", purchase_id="p1"),
        event("a", "issue", 1, "2026-01-03", order_id="a"),
        event("b", "issue", 1, "2026-01-04", order_id="b"),
        event("back", "return", 1, "2026-01-05", reverses_event_id="a"),
        event("c", "issue", 1, "2026-01-06", order_id="c"),
        event("d", "issue", 1, "2026-01-07", order_id="d"), purchases=[purchase(qty=3, amount=1000)])
    result = calculate_inventory(raw)
    assert result["can_confirm"]
    assert cost(result, "a") == 0
    assert sum(row["cost_cents"] for row in result["order_costs"]) == 1000
    assert result["positions"][0]["value_cents"] == 0
    assert units("1.2345") == 12345
    with pytest.raises(ValueError):
        units("0.00001")


@pytest.mark.parametrize("change,code", [
    (lambda raw: raw.update(openings=[]), "inventory_opening_missing"),
    (lambda raw: raw["openings"][0].update(cost_cents=None), "inventory_opening_value_unknown"),
    (lambda raw: raw["events"][-1].update(quantity_units=11*SCALE), "inventory_issue_exceeds_stock"),
    (lambda raw: raw["events"][-1].update(order_id=None), "inventory_issue_order_missing"),
    (lambda raw: raw["policy"].update(locked=False), "inventory_policy_not_locked"),
])
def test_missing_or_conflicting_basis_never_creates_zero_asset(change, code):
    raw = facts(event("r", "receipt", 10, "2026-01-02", purchase_id="p1"),
        event("i", "issue", 2, "2026-01-03", order_id="o"))
    change(raw)
    result = calculate_inventory(raw)
    assert code in codes(result)
    assert result["positions"][0]["value_cents"] is None


def test_return_requires_exact_original_issue_and_cannot_exceed_it():
    base = [event("r", "receipt", 10, "2026-01-02", purchase_id="p1"),
        event("i", "issue", 2, "2026-01-03", order_id="o")]
    wrong = calculate_inventory(facts(*base, event("back", "return", 1, "2026-01-04", reverses_event_id="wrong")))
    assert "inventory_return_original_issue_missing" in codes(wrong)
    excess = calculate_inventory(facts(*base, event("back", "return", 3, "2026-01-04", reverses_event_id="i")))
    assert "inventory_return_exceeds_issue" in codes(excess)


def test_same_day_sequence_is_required_and_future_movements_are_excluded():
    raw = facts(event("r", "receipt", 10, "2026-01-02", purchase_id="p1"),
        event("i", "issue", 2, "2026-01-02", order_id="o"))
    assert "inventory_event_order_unconfirmed" in codes(calculate_inventory(raw))
    raw["events"][0]["sequence"] = 1; raw["events"][1]["sequence"] = 2
    assert calculate_inventory(raw)["can_confirm"]
    raw["events"][1]["occurred_on"] = "2027-01-01"
    result = calculate_inventory(raw)
    assert result["order_costs"] == [] and result["positions"][0]["value_cents"] == 1000


def test_late_actual_price_adjusts_original_order_and_remaining_stock_once():
    raw = facts(event("r", "receipt", 10, "2026-01-02", purchase_id="p1"),
        event("i", "issue", 6, "2026-01-03", order_id="o"))
    old = calculate_inventory(raw)
    frozen = copy.deepcopy(old)
    raw["purchases"][0]["cost_versions"].append({"id": "actual-late", "amount_cents": 1500,
        "recorded_on": "2026-02-01", "evidence": {"invoice": "late confirmed price"}})
    new = calculate_inventory(raw, previous=old)
    assert old == frozen
    assert cost(new, "o") == 900 and new["positions"][0]["value_cents"] == 600
    changes = {r["id"]: r["adjustment_cents"] for r in new["cost_adjustments"]}
    assert changes == {"claim:i:r": 300, "asset:r": 200}
    assert [r["adjustment_cents"] for r in new["purchase_assignment_adjustments"]] == [500]
    assert all(not r["is_additional_expense"] for r in new["cost_adjustments"])
    assert calculate_inventory(raw, previous=new)["cost_adjustments"] == []


def test_purchase_assignments_plus_unassigned_equal_bill_without_consuming_stock():
    raw = facts(event("r", "receipt", 3, "2026-01-02", purchase_id="p1"), purchases=[purchase(qty=3, amount=1000)])
    raw["purchase_allocations"] = [{"id": "a", "purchase_id": "p1", "quantity_units": SCALE,
        "order_id": "a", "material_code": "AC1"}, {"id": "b", "purchase_id": "p1", "quantity_units": SCALE,
        "order_id": "b", "material_code": "AC1"}]
    result = calculate_inventory(raw)
    assert sum(r["cost_cents"] for r in result["purchase_allocations"]) == 1000
    assert result["positions"][0]["value_cents"] == 1000 and not result["order_costs"]
    assert all(r["is_consumption"] is False for r in result["purchase_allocations"])


def test_partial_receipts_are_prorated_from_one_original_bill_not_duplicated():
    raw = facts(event("r1", "receipt", 1, "2026-01-02", purchase_id="p1"),
        event("r2", "receipt", 2, "2026-01-03", purchase_id="p1"), purchases=[purchase(qty=3, amount=1000)])
    result = calculate_inventory(raw)
    assert [r["amount_cents"] for r in result["lots"]] == [333, 667]
    calc = SimpleNamespace(batch="1")
    rows = build_inventory_rows(calc, result)[TABLE]
    assert all(r["采购总成本分"] == 1000 for r in rows if r["业务类型"] == "asset")


def native():
    tables = {name: [] for name in REQUIRED_TABLES}
    tables["materials"] = [{"id": 1, "code": "AC1", "unit": "件", "is_custom": False, "price": "999"}]
    tables["part_inventory"] = [{"id": 1, "warehouse": "w", "material_code": "AC1", "spec": "10mm",
        "unit": "件", "physical_qty": "10", "locked_qty": "2", "defective_qty": "0"}]
    tables["part_purchases"] = [{"id": 1, "purchase_no": "P1", "material_code": "AC1", "qty": "10",
        "amount": "10", "freight": "0", "total_amount": "10", "purchase_date": "2026-01-01"}]
    return {"as_of": "2026-12-03", "tables": tables}


def test_policy_derives_exact_unique_groups_and_never_prices_stock_from_current_material():
    raw = native(); before = copy.deepcopy(raw)
    saved = derive_policy(raw)
    assert saved["locked"] and len(saved["groups"]) == 1
    assert saved["groups"][0]["method"] == "moving_average"
    normalized = normalize_inventory(raw, policy=saved)
    result = calculate_inventory(normalized)
    assert raw == before and result["positions"][0]["value_cents"] is None
    assert normalized["purchases"][0]["cost_versions"][0]["amount_cents"] == 1000
    raw["tables"]["materials"][0]["is_custom"] = True
    assert derive_policy(raw)["groups"][0]["method"] == "batch_actual"


@pytest.mark.parametrize("edit", [
    lambda raw: raw["tables"]["part_inventory"][0].pop("spec"),
    lambda raw: raw["tables"]["part_inventory"].append(copy.deepcopy(raw["tables"]["part_inventory"][0])),
    lambda raw: raw["tables"]["materials"].append({"code": "AC1", "unit": "米", "is_custom": False}),
])
def test_policy_never_guesses_ambiguous_or_missing_specification(edit):
    raw = native(); edit(raw)
    derived = derive_policy(raw)
    assert not derived["groups"] and derived["exceptions"]


def test_native_lock_is_not_consumption_and_created_at_is_not_business_date():
    raw = native(); p = derive_policy(raw)
    raw["tables"]["inventory_lock_ledger"] = [{"id": 1, "warehouse": "w", "material_code": "AC1",
        "kind": "lock", "qty": "2", "created_at": "2026-01-01T00:00:00+08:00"},
        {"id": 2, "warehouse": "w", "material_code": "AC1", "kind": "consume", "qty": "2",
         "created_at": "2026-01-02T00:00:00+08:00"}]
    normalized = normalize_inventory(raw, policy=p)
    assert normalized["events"][0]["kind"] == "reservation"
    assert normalized["events"][1]["occurred_on"] is None
    assert "inventory_actual_event_date_missing" in codes(normalized)


def test_stale_event_link_cannot_assign_old_lot_or_date_to_changed_quantity():
    raw = native(); p = derive_policy(raw)
    event = {"id": 1, "warehouse": "w", "material_code": "AC1", "kind": "inbound", "qty": "10"}
    raw["tables"]["inventory_lock_ledger"] = [event]
    evidence = {"schema": EVIDENCE_SCHEMA, "event_links": [{"source_id": "inventory_lock_ledger:1",
        "source_hash": digest(event), "group_id": p["groups"][0]["id"], "occurred_on": "2026-01-02",
        "purchase_id": "1", "evidence": {"receipt": "R1"}}]}
    okay = normalize_inventory(raw, policy=p, evidence=evidence)
    assert okay["events"][0]["occurred_on"] == "2026-01-02"
    event["qty"] = "20"
    changed = normalize_inventory(raw, policy=p, evidence=evidence)
    assert changed["events"][0]["occurred_on"] is None
    assert "inventory_stale_or_duplicate_event_evidence" in codes(changed)


def test_repeated_invoice_header_is_not_reused_as_each_line_cost():
    raw = native()
    raw["tables"]["part_purchases"] = [{"id": i, "source_file_id": 1, "qty": "1", "material_code": "AC1",
        "amount": "10", "freight": None, "total_amount": "20", "purchase_date": "2026-01-01"} for i in (1, 2)]
    normalized = normalize_inventory(raw, policy=derive_policy(raw))
    assert all(p["cost_versions"][0]["amount_cents"] is None for p in normalized["purchases"])


class FormulaFake:
    def __init__(self):
        self.batch = "7"; self.fields = {}; self.formulas = {}
    def ensure_input_field(self, key, spec):
        self.fields.setdefault(key, {})[spec["field_name"]] = spec
    def ref(self, key, name, current=False):
        return ("other:" if current else "self:") + name
    def formula(self, key, name, expression):
        self.formulas[name] = expression
        return "self:" + name
    def filtered(self, source, column, dest, matches, **kwargs):
        return "SUM_SAME_LOT_NON_ASSET"


def test_formula_contract_uses_original_bill_and_rational_spans_with_unknown_flags():
    result = calculate_inventory(facts(event("r", "receipt", 10, "2026-01-02", purchase_id="p1"),
        event("i", "issue", 2, "2026-01-03", order_id="o")))
    calc = FormulaFake()
    install_inventory_formulas(calc)
    rows = build_inventory_rows(calc, result)
    expected = expected_inventory_values(calc)
    assert "self:采购总成本分" in calc.formulas["批次成本分"]
    assert "self:批次成本分" in calc.formulas["基础成本分"]
    assert "SUM_SAME_LOT_NON_ASSET" in calc.formulas["核算成本分"]
    assert expected[TABLE]["7:claim:i:r"]["核算成本分"] == 200
    assert expected[TABLE]["7:asset:r"]["核算成本分"] == 800
    assert all("核算成本分" not in row for row in rows[TABLE])


def test_current_stock_without_an_opening_is_explicitly_unconfirmed():
    raw = native()
    result = calculate_inventory(normalize_inventory(raw, policy=derive_policy(raw)))
    assert not result["can_confirm"] and "inventory_opening_missing" in codes(result)


@pytest.mark.parametrize("change", [
    lambda raw: raw["purchases"][0]["cost_versions"][0].update(amount_cents=True),
    lambda raw: raw["purchases"][0]["cost_versions"][0].update(evidence={}),
    lambda raw: raw["purchases"][0]["cost_versions"].append({"id": "p1:v1", "amount_cents": 500,
        "recorded_on": "2026-02-01", "evidence": {"invoice": "changed identity"}}),
])
def test_pure_entry_rejects_unproven_or_conflicting_cost_version(change):
    raw = facts(event("r", "receipt", 10, "2026-01-02", purchase_id="p1"))
    change(raw)
    result = calculate_inventory(raw)
    assert not result["can_confirm"]
    assert result["positions"][0]["value_cents"] is None


def product_native():
    raw = native()
    raw["tables"]["part_inventory"] = []
    raw["tables"]["product_inventory"] = [{"id": 1, "warehouse": "w", "product_code": "PD1",
        "sku": "S1", "spec": "60cm", "unit": "件", "physical_qty": "2", "locked_qty": "0"}]
    raw["tables"]["factory_orders"] = [{"id": 11, "source_order_id": None, "product_code": "PD1",
        "sku": "S1", "qty": 2, "factory_bill_amount": "18.01", "expected_amount": "9999",
        "factory_order_no": "F11", "order_date": "2026-01-01"}]
    raw["tables"]["product_stock_movement"] = [{"id": 12, "warehouse": "w", "product_code": "PD1",
        "reason": "restock_receipt", "entity_type": "factory_order", "entity_id": 11,
        "occurred_on": "2026-01-03", "qty": "2"}]
    p = derive_policy(raw)
    evidence = {"schema": EVIDENCE_SCHEMA, "openings": [{"id": "zero", "group_id": p["groups"][0]["id"],
        "quantity": "0", "cost_cents": 0, "occurred_on": "2025-12-31", "evidence": {"count": "zero"}}]}
    return raw, p, evidence


def test_product_factory_restock_uses_exact_sku_and_actual_factory_bill():
    raw, p, evidence = product_native()
    result = calculate_inventory(normalize_inventory(raw, policy=p, evidence=evidence))
    assert result["can_confirm"]
    assert result["positions"][0]["value_cents"] == 1801
    assert result["lots"][0]["source_id"] == "factory_orders:11"
    raw["tables"]["factory_orders"][0]["factory_bill_amount"] = None
    unknown = calculate_inventory(normalize_inventory(raw, policy=p, evidence=evidence))
    assert "inventory_receipt_cost_unknown" in codes(unknown)
    assert unknown["positions"][0]["value_cents"] is None


@pytest.mark.parametrize("change", [
    lambda raw: raw["tables"]["product_stock_movement"][0].update(qty="-2"),
    lambda raw: raw["tables"]["factory_orders"][0].update(sku="OTHER"),
    lambda raw: raw["tables"]["factory_orders"][0].update(source_order_id=7),
])
def test_factory_restock_identity_or_direction_conflict_cannot_value_stock(change):
    raw, p, evidence = product_native(); change(raw)
    result = calculate_inventory(normalize_inventory(raw, policy=p, evidence=evidence))
    assert not result["can_confirm"]
    assert result["positions"][0]["value_cents"] is None


def coverage_fixture():
    inventory = calculate_inventory(facts(event("r", "receipt", 10, "2026-01-02", purchase_id="p1"),
        event("i", "issue", 6, "2026-01-03", order_id="o")))
    component = {"id": "order:o:parts", "order_id": "o", "month": "2026-01", "category": "parts",
        "quantity": 2, "estimate_cents": 2000, "actuals": [], "source_basis": {}}
    normalized = {"components": [component], "payments": [{"id": "cash"}],
        "allocations": [{"component_id": component["id"], "payment_id": "cash", "amount_cents": 600}]}
    coverage = {"id": "c", "component_id": component["id"], "component_hash": digest(component),
        "start": 0, "quantity": 1, "issue_ids": ["i"], "complete_scope": True,
        "evidence": {"verified": "one of two complete BOM scopes"}}
    return normalized, inventory, coverage


def test_inventory_replaces_exact_estimate_range_and_keeps_payment_links():
    normalized, inventory, entry = coverage_fixture()
    frozen = copy.deepcopy(normalized)
    result = apply_inventory_coverage(normalized, inventory, [entry])
    assert not result["exceptions"] and normalized == frozen
    actual = result["normalized"]["components"][0]["actuals"][0]
    assert actual["amount_cents"] == 600 and actual["quantity"] == 1
    assert result["normalized"]["components"][0]["estimate_cents"] == 2000
    assert result["normalized"]["allocations"] == frozen["allocations"]
    assert result["normalized"]["payments"] == frozen["payments"]


def test_existing_manual_actual_is_reconciled_without_adding_inventory_again():
    normalized, inventory, entry = coverage_fixture()
    component = normalized["components"][0]
    component["actuals"] = [{"id": "manual", "start": 0, "quantity": 1, "amount_cents": 600,
        "final": True, "evidence": {"manual": "original confirmed parts"}}]
    entry["component_hash"] = digest(component)
    result = apply_inventory_coverage(normalized, inventory, [entry])
    assert result["coverage"][0]["status"] == "reconciled_existing_actual"
    assert result["normalized"] == normalized
    component["actuals"][0]["amount_cents"] = 601
    entry["component_hash"] = digest(component)
    bad = apply_inventory_coverage(normalized, inventory, [entry])
    assert "inventory_coverage_existing_actual_conflict" in codes(bad)
    assert bad["normalized"] == normalized


@pytest.mark.parametrize("change", [
    lambda entry: entry.update(component_hash="stale"),
    lambda entry: entry.update(complete_scope=False),
    lambda entry: entry.update(quantity=3),
    lambda entry: entry.update(issue_ids=["missing"]),
])
def test_inventory_coverage_missing_scope_never_removes_original_conservative_estimate(change):
    normalized, inventory, entry = coverage_fixture(); change(entry)
    result = apply_inventory_coverage(normalized, inventory, [entry])
    assert result["exceptions"] and result["normalized"] == normalized


def test_one_issue_cannot_cover_two_components_even_with_two_individual_proofs():
    normalized, inventory, entry = coverage_fixture()
    second = copy.deepcopy(entry); second["id"] = "c2"
    result = apply_inventory_coverage(normalized, inventory, [entry, second])
    assert not result["coverage"]
    assert result["normalized"] == normalized


def test_return_net_cost_replaces_scope_without_creating_another_payment():
    normalized, _, entry = coverage_fixture()
    inventory = calculate_inventory(facts(event("r", "receipt", 10, "2026-01-02", purchase_id="p1"),
        event("i", "issue", 6, "2026-01-03", order_id="o"),
        event("back", "return", 2, "2026-01-04", reverses_event_id="i")))
    result = apply_inventory_coverage(normalized, inventory, [entry])
    assert result["normalized"]["components"][0]["actuals"][0]["amount_cents"] == 400
    assert result["normalized"]["payments"] == normalized["payments"]


def test_defective_repair_scrap_and_supplier_refund_keep_distinct_asset_and_money_effects():
    raw = facts(event("r", "receipt", 10, "2026-01-02", purchase_id="p1"),
        event("bad", "defect_out", 4, "2026-01-03"),
        event("repair", "defect_repair", 1, "2026-01-04", reverses_event_id="bad", supplier_return_id="s1"),
        event("scrap", "scrap", 1, "2026-01-05", reverses_event_id="bad", supplier_return_id="s2"),
        event("refund", "supplier_return", 1, "2026-01-06", reverses_event_id="bad", supplier_return_id="s3"))
    raw["supplier_returns"] = [{"id": "s1", "amount_cents": 7}, {"id": "s2", "amount_cents": 100},
        {"id": "s3", "amount_cents": 80, "status": "open"}]
    raw["source_positions"] = [{"group_id": "g", "physical_units": 7*SCALE, "defective_units": SCALE}]
    result = calculate_inventory(raw)
    assert result["can_confirm"] and result["positions"][0]["value_cents"] == 800
    assert result["positions"][0]["defective_units_numerator"] == SCALE
    effects = {r["kind"]: r for r in result["supplier_dispositions"]}
    assert effects["defect_repair"]["expense_cents"] == 7
    assert effects["scrap"]["expense_cents"] == 100
    assert effects["supplier_return"]["expense_cents"] == 20
    assert effects["supplier_return"]["refund_receivable_cents"] == 80
    assert effects["supplier_return"]["money_status"] == "open"
    assert not result["order_costs"]
    assert all(r["is_cash_payment"] is False for r in effects.values())
    assert result["lots"][0]["net_issued_cents"] + result["lots"][0]["remaining_value_cents"] == 1000


def test_bad_goods_cannot_be_issued_as_good_stock():
    raw = facts(event("r", "receipt", 10, "2026-01-02", purchase_id="p1"),
        event("bad", "defect_out", 4, "2026-01-03"),
        event("i", "issue", 7, "2026-01-04", order_id="o"))
    result = calculate_inventory(raw)
    assert "inventory_issue_exceeds_stock" in codes(result)


def test_disposition_requires_original_defect_and_cannot_resolve_it_twice():
    raw = facts(event("r", "receipt", 10, "2026-01-02", purchase_id="p1"),
        event("bad", "defect_out", 1, "2026-01-03"),
        event("s1", "scrap", 1, "2026-01-04", reverses_event_id="bad", supplier_return_id="s1"),
        event("s2", "scrap", 1, "2026-01-05", reverses_event_id="bad", supplier_return_id="s2"))
    raw["supplier_returns"] = [{"id": "s1", "amount_cents": 100}, {"id": "s2", "amount_cents": 100}]
    result = calculate_inventory(raw)
    assert "inventory_disposition_exceeds_defect" in codes(result)
    assert result["positions"][0]["value_cents"] is None


def test_receipt_reversal_removes_only_its_remaining_original_lot_without_profit():
    raw = facts(event("r", "receipt", 10, "2026-01-02", purchase_id="p1"),
        event("rev", "receipt_reversal", 10, "2026-01-03", reverses_event_id="r"))
    result = calculate_inventory(raw)
    assert result["can_confirm"] and result["positions"][0]["value_cents"] == 0
    assert not result["order_costs"]
    assert not result["events"][-1]["affects_profit"]
    raw["events"].insert(1, event("i", "issue", 2, "2026-01-02", order_id="o", sequence=2))
    raw["events"][0]["sequence"] = 1
    invalid = calculate_inventory(raw)
    assert "inventory_issue_exceeds_stock" in codes(invalid)


def independent_formula_values(rows):
    """Evaluate published operand contract with Decimal, not production Fractions."""
    with localcontext() as context:
        context.prec = 90
        def rd(a, b, c):
            return int((Decimal(a) * Decimal(b) / Decimal(c)).quantize(Decimal(1), rounding=ROUND_HALF_UP))
        bases = {}
        for row in rows:
            batch = rd(row["采购总成本分"],row["收货终点分子"],row["收货终点分母"]) - rd(row["采购总成本分"],row["收货起点分子"],row["收货起点分母"])
            value = row["方向"] * (rd(batch,row["终点分子"],row["终点分母"]) - rd(batch,row["起点分子"],row["起点分母"]))
            bases[row["记录编号"]] = value if row["金额已知"] else 0
        return {row["记录编号"]: None if not row["金额已知"] else bases[row["记录编号"]] -
            (sum(bases[other["记录编号"]] for other in rows if other["批次"]==row["批次"]
                and other["采购批次"]==row["采购批次"] and other["业务类型"]!="asset") if row["业务类型"]=="asset" else 0)
            for row in rows}


@pytest.mark.parametrize("seed", range(20))
def test_random_return_reissue_sequences_conserve_cost_and_match_independent_formula_oracle(seed):
    rng = random.Random(seed)
    first, second = rng.randrange(1, 500), rng.randrange(1, 500)
    raw = facts(event("r1", "receipt", 10, "2026-01-01", purchase_id="p1"),
        event("r2", "receipt", 10, "2026-01-02", purchase_id="p2"),
        purchases=[purchase("p1",amount=first), purchase("p2",amount=second)])
    stock, issued = 20, {}
    for index in range(20):
        when = (date(2026,1,3)+timedelta(days=index)).isoformat()
        options = [(k,v) for k,v in issued.items() if v]
        if options and (not stock or rng.random()<0.4):
            original, remaining = rng.choice(options); qty=rng.randint(1,remaining)
            raw["events"].append(event("b"+str(index),"return",qty,when,reverses_event_id=original))
            issued[original]-=qty; stock+=qty
        elif stock:
            qty=rng.randint(1,stock); identity="i"+str(index)
            raw["events"].append(event(identity,"issue",qty,when,order_id=identity))
            stock-=qty; issued[identity]=qty
    result=calculate_inventory(raw)
    assert result["can_confirm"], result["exceptions"]
    assert sum(r["cost_cents"] for r in result["order_costs"]) + result["positions"][0]["value_cents"] == first+second
    assert all(r["cost_cents"] >= 0 for r in result["order_costs"])
    assert Fraction(result["positions"][0]["calculated_units_numerator"],result["positions"][0]["calculated_units_denominator"]) == stock*SCALE
    calc=SimpleNamespace(batch="oracle")
    rows=build_inventory_rows(calc,result)[TABLE]
    actual=independent_formula_values(rows)
    expected={key:value["核算成本分"] for key,value in expected_inventory_values(calc)[TABLE].items()}
    assert actual == expected
    raw["purchases"][0]["cost_versions"].append({"id":"late","amount_cents":first+101,
        "recorded_on":"2026-02-01","evidence":{"bill":"late actual"}})
    changed=calculate_inventory(raw,previous=result)
    assert sum(r["adjustment_cents"] for r in changed["cost_adjustments"]) == 101
    assert sum(r["adjustment_cents"] for r in changed["purchase_assignment_adjustments"]) == 101
    rows=build_inventory_rows(calc,changed)[TABLE]
    assert independent_formula_values(rows)=={key:value["核算成本分"] for key,value in expected_inventory_values(calc)[TABLE].items()}


def integrated_inventory_snapshot(*, returned=False, late=False, previous=None):
    raw=native(); raw.update(batch_id="inventory-proof",months=["2026-01"],
        source_version="captured-inventory-proof-v1",formula_version="unified-finance-v1")
    raw["tables"]["part_inventory"][0].update(physical_qty="4",locked_qty="0")
    raw["tables"]["orders"]=[{"id":1,"order_no":"o"}]
    events=[{"id":1,"warehouse":"w","material_code":"AC1","kind":"inbound","qty":"10","source_kind":"part_purchase","source_id":1},
        {"id":2,"warehouse":"w","material_code":"AC1","kind":"consume","qty":"6","source_kind":"order","source_id":1}]
    if returned:
        events.append({"id":3,"warehouse":"w","material_code":"AC1","kind":"return_in","qty":"2","source_kind":"order","source_id":1})
    raw["tables"]["inventory_lock_ledger"]=events
    raw["inventory_policy"]=derive_policy(raw)
    # Persist the first captured policy across later physical-stock changes.
    # Re-deriving per scenario would be a method-policy version change.
    if returned:
        raw["tables"]["part_inventory"][0]["physical_qty"]="6"
    group=raw["inventory_policy"]["groups"][0]["id"]
    component={"id":"order:o:parts","order_id":"o","month":"2026-01","category":"parts",
        "quantity":2,"estimate_cents":2000,"actuals":[],"source_basis":{}}
    raw["normalized"]={"orders":[{"id":"o","month":"2026-01","gross_cents":10000}],
        "components":[component],"accounts":[],"cash_events":[],"payments":[],"allocations":[],
        "receivables":[{"id":"receipt:o","order_id":"o","received_cents":10000,"settlement_fee_cents":0,
            "evidence":{"source":"confirmed platform settlement for synthetic test"}}]}
    raw["inventory_evidence"]={"schema":EVIDENCE_SCHEMA,
        "openings":[{"id":"zero","group_id":group,"occurred_on":"2025-12-31","quantity":"0","cost_cents":0,"evidence":{"count":"confirmed opening"}}],
        "event_links":[{"source_id":"inventory_lock_ledger:"+str(e["id"]),"source_hash":digest(e),
            "group_id":group,"occurred_on":"2026-01-0"+str(e["id"]+1),
            "reverses_event_id":"inventory_lock_ledger:2" if e["id"]==3 else None,
            "evidence":{"original":"receipt or issue document "+str(e["id"])}} for e in events],
        "cost_coverage":[{"id":"whole-scope-1-of-2","component_id":component["id"],"component_hash":digest(component),
            "start":0,"quantity":1,"issue_ids":["inventory_lock_ledger:2"],"complete_scope":True,
            "evidence":{"scope":"first of two separately priced complete material sets"}}]}
    if late:
        raw["inventory_evidence"]["cost_versions"]=[{"id":"late-invoice-v2","purchase_id":"1","amount_cents":1500,
            "recorded_on":"2026-02-01","source_hash":digest(raw["tables"]["part_purchases"][0]),"evidence":{"invoice":"corrected confirmed original"}}]
    if previous is not None:
        raw["inventory_previous"]=copy.deepcopy(previous)
    return raw


def test_engine_inventory_scope_is_single_cost_with_uncovered_estimate_and_original_input_hash():
    from app.services.unified_finance_engine import calculate, digest as engine_digest
    raw=integrated_inventory_snapshot();frozen=copy.deepcopy(raw)
    result=calculate(raw)
    assert raw==frozen and result["input_hash"]==engine_digest(raw)
    assert result["can_publish"],result["datasets"]["exceptions"]
    assert result["totals"]["cost_cents"]==1600
    assert result["totals"]["profit_cents"]==8400
    assert result["datasets"]["inventory_state"]==[{"id":"inventory-state","value":result["inventory"]}]
    assert result["inventory_coverage"][0]["actual_ids"]==["inventory-coverage:whole-scope-1-of-2"]
    returned=calculate(integrated_inventory_snapshot(returned=True,previous=result["inventory"]))
    assert returned["can_publish"],returned["datasets"]["exceptions"]
    assert returned["totals"]["cost_cents"]==1400
    late=calculate(integrated_inventory_snapshot(returned=True,late=True,previous=returned["inventory"]))
    assert late["can_publish"],late["datasets"]["exceptions"]
    assert late["totals"]["cost_cents"]==1600
    assert late["inventory"]["positions"][0]["value_cents"]==900
    assert late["datasets"]["inventory_adjustments"]
    assert late["datasets"]["payments"]==[]
    assert late["result_hash"]==engine_digest({k:v for k,v in late.items() if k!="result_hash"})


def test_engine_inventory_gaps_keep_original_costs_but_block_financial_completion():
    from app.services.unified_finance_engine import calculate
    raw=integrated_inventory_snapshot();raw["inventory_evidence"]["openings"]=[]
    result=calculate(raw)
    assert not result["can_publish"]
    assert result["totals"]["cost_cents"]==2000
    assert result["inventory"]["positions"][0]["value_cents"] is None


def account_control_fixture(month="2026-11",missing=False):
    from app.services.unified_finance_period_control import reconcile_account_month
    from app.services.unified_finance_engine import calculate
    raw={"batch_id":"account-controls", "as_of":"2026-12-03","months":[month],
        "source_version":"source","formula_version":"v1","normalized":{
            "orders":[{"id":"o","month":month,"gross_cents":1000}],
            "components":[{"id":"c","order_id":"o","month":month,"category":"parts","quantity":1,"estimate_cents":300,"actuals":[]}],
            "accounts":[],"cash_events":[],"receivables":[{"id":"receipt:o","order_id":"o","received_cents":1000,
                "settlement_fee_cents":0,"evidence":{"source":"confirmed settlement test"}}]}}
    control=reconcile_account_month(account="main",month=month,documents=[],cash_rows=[],as_of=raw["as_of"])
    raw["account_control_evidence"]={"controls":[control],"expected_accounts":["main"],"archive_issues":[]}
    return raw,calculate(raw)


def test_engine_original_control_gap_blocks_completion_without_changing_profit():
    raw,result=account_control_fixture()
    assert not result["can_publish"]
    assert result["totals"]["profit_cents"]==700
    row=result["datasets"]["account_controls"][0]
    assert row["verification_status"]=="needs_review"
    assert row["source_controls"]=={}


def test_engine_current_incomplete_month_is_visible_in_progress_not_fake_verified():
    raw,result=account_control_fixture("2026-12")
    assert result["can_publish"]
    assert result["datasets"]["account_controls"][0]["verification_status"]=="in_progress"
    assert all(not r["blocking"] for r in result["datasets"]["exceptions"])
    assert result["totals"]["profit_cents"]==700


def test_engine_control_hash_or_real_current_month_conflicts_are_never_downgraded_to_pending():
    from app.services.unified_finance_engine import calculate
    from app.services.unified_finance_period_control import digest as control_digest
    raw,_=account_control_fixture("2026-12")
    raw["account_control_evidence"]["controls"][0]["issues"].append("invalid_or_undated_erp_cash")
    changed=calculate(raw)
    assert not changed["can_publish"]
    assert changed["datasets"]["account_controls"][0]["verification_status"]=="needs_review"
    ctl=raw["account_control_evidence"]["controls"][0]
    ctl["control_hash"]=control_digest({k:v for k,v in ctl.items() if k!="control_hash"})
    assert not calculate(raw)["can_publish"]


def test_engine_price_dataset_copies_original_operands_not_budget_rows():
    from app.services.unified_finance_engine import calculate
    raw=integrated_inventory_snapshot()
    raw["normalized"]["price_formula_rows"]=[{"id":"price:1","quantity":2,"unit_amount_cents":400}]
    result=calculate(raw)
    assert result["datasets"]["price_calculations"]==raw["normalized"]["price_formula_rows"]
    result["datasets"]["price_calculations"][0]["quantity"]=99
    assert raw["normalized"]["price_formula_rows"][0]["quantity"]==2


def test_engine_controls_missing_expected_account_cannot_succeed_with_empty_control_list():
    from app.services.unified_finance_engine import calculate
    raw,_=account_control_fixture()
    raw["normalized"]["accounts"]=[{"id":"account:main","kind":"cash","as_of":raw["as_of"],
        "balance_cents":1000,"available_cents":1000}]
    raw["account_control_evidence"]={"controls":[],"archive_issues":[]}
    result=calculate(raw)
    assert not result["can_publish"]
    assert any(r["code"]=="account_control_missing" for r in result["datasets"]["exceptions"])


def test_native_supplier_disposal_links_original_stock_and_money_without_creating_order_refund():
    raw=native();raw["tables"]["part_inventory"][0].update(physical_qty="8",locked_qty="0",defective_qty="0")
    movements=[{"id":1,"warehouse":"w","material_code":"AC1","kind":"inbound","qty":"10","source_kind":"purchase","source_id":1},
        {"id":2,"warehouse":"w","material_code":"AC1","kind":"defect_out","qty":"2","source_kind":"defect"},
        {"id":3,"warehouse":"w","material_code":"AC1","kind":"defect_return","qty":"2","source_kind":"defect"}]
    raw["tables"]["inventory_lock_ledger"]=movements
    raw["tables"]["part_returns"]=[{"id":9,"warehouse":"w","material_code":"AC1","qty":"2","disposition":"returned",
        "amount_kind":"refund","amount":"1.80","processed_at":"2026-01-04","status":"open","related_purchase_no":"P1"}]
    saved=derive_policy(raw);group=saved["groups"][0]["id"]
    evidence={"schema":EVIDENCE_SCHEMA,"openings":[{"id":"zero","group_id":group,"quantity":"0","cost_cents":0,
        "occurred_on":"2025-12-31","evidence":{"count":"zero"}}],"event_links":[
        {"source_id":"inventory_lock_ledger:"+str(row["id"]),"source_hash":digest(row),"group_id":group,
            "occurred_on":"2026-01-0"+str(row["id"]+1),"evidence":{"original":"source "+str(row["id"])},
            "reverses_event_id":"inventory_lock_ledger:2" if row["id"]==3 else None,
            "supplier_return_id":"part_returns:9" if row["id"]==3 else None} for row in movements]}
    result=calculate_inventory(normalize_inventory(raw,policy=saved,evidence=evidence))
    assert result["can_confirm"] and not result["order_costs"]
    assert result["positions"][0]["value_cents"]==800
    assert result["supplier_dispositions"][0]["refund_receivable_cents"]==180
    assert result["supplier_dispositions"][0]["expense_cents"]==20
    raw["tables"]["part_returns"][0]["qty"]="3"
    wrong=calculate_inventory(normalize_inventory(raw,policy=saved,evidence=evidence))
    assert "inventory_supplier_return_movement_link_required" in codes(wrong)
    assert wrong["positions"][0]["value_cents"] is None


def test_pure_event_without_source_evidence_cannot_cost_stock():
    raw=facts(event("r","receipt",10,"2026-01-02",purchase_id="p1"))
    raw["events"][0]["evidence"]={}
    result=calculate_inventory(raw)
    assert "inventory_event_unproven" in codes(result)
    assert result["positions"][0]["value_cents"] is None


def test_two_different_equal_cost_issues_cannot_claim_the_same_component_scope_twice():
    normalized,_,entry=coverage_fixture()
    inventory=calculate_inventory(facts(event("r","receipt",10,"2026-01-02",purchase_id="p1"),
        event("i1","issue",1,"2026-01-03",order_id="o"),event("i2","issue",1,"2026-01-04",order_id="o")))
    entry["issue_ids"]=["i1"]
    second=copy.deepcopy(entry);second.update(id="c2",issue_ids=["i2"])
    result=apply_inventory_coverage(normalized,inventory,[entry,second])
    assert "inventory_coverage_scope_reused" in codes(result)
    assert result["coverage"]==[] and result["normalized"]==normalized
    second["start"]=1
    separated=apply_inventory_coverage(normalized,inventory,[entry,second])
    assert not separated["exceptions"]
    assert sum(a["amount_cents"] for a in separated["normalized"]["components"][0]["actuals"])==200


def test_removed_prior_issue_is_an_unknown_adjustment_never_silent_zero():
    raw=facts(event("r","receipt",10,"2026-01-02",purchase_id="p1"),
        event("i","issue",2,"2026-01-03",order_id="o"))
    previous=calculate_inventory(raw)
    raw["events"].pop()
    result=calculate_inventory(raw,previous=previous)
    assert not result["can_confirm"] and "inventory_previous_cost_item_missing" in codes(result)
    missing=next(r for r in result["cost_adjustments"] if r["id"]=="claim:i:r")
    assert missing["previous_cost_cents"]==200 and missing["cost_cents"] is None
    assert missing["adjustment_cents"] is None


def test_corrupted_previous_state_cannot_hide_a_late_adjustment():
    raw=facts(event("r","receipt",10,"2026-01-02",purchase_id="p1"))
    previous=calculate_inventory(raw);previous["formula_rows"][0]["cost_cents"]=99
    result=calculate_inventory(raw,previous=previous)
    assert not result["can_confirm"] and "inventory_previous_state_invalid" in codes(result)


def test_unconfirmed_source_event_stays_visible_in_foundation_events():
    raw=facts(event("i","issue",2,"2026-01-03",order_id="o"))
    raw["events"][0]["occurred_on"]=None
    result=calculate_inventory(raw)
    assert result["events"][0]["id"]=="i" and result["events"][0]["cost_cents"] is None
    assert result["events"][0]["calculation_status"]=="unconfirmed"


def test_shared_invoice_freight_is_not_added_to_each_material_line():
    raw=native()
    raw["tables"]["part_purchases"]=[{"id":i,"purchase_no":"P"+str(i),"source_file_id":7,
        "material_code":"AC1","qty":"1","amount":"10","freight":"5","total_amount":"25",
        "purchase_date":"2026-01-01"} for i in [1,2]]
    normalized=normalize_inventory(raw,policy=derive_policy(raw))
    assert all(p["cost_versions"][0]["amount_cents"] is None for p in normalized["purchases"])
    assert "inventory_freight_allocation_unconfirmed" in codes(normalized)


def test_proven_cost_amendment_can_close_original_missing_price_without_erasing_its_history():
    snapshot=integrated_inventory_snapshot()
    purchase=snapshot["tables"]["part_purchases"][0]
    purchase.update(amount=None,freight=None,total_amount=None,purchase_date=None)
    snapshot["inventory_evidence"]["cost_versions"]=[{"id":"confirmed-cost","purchase_id":"1","amount_cents":1000,
        "recorded_on":"2026-01-02","source_hash":digest(purchase),"evidence":{"invoice":"original receipt now checked"}}]
    facts_=normalize_inventory(snapshot)
    result=calculate_inventory(facts_)
    assert result["can_confirm"],result["exceptions"]
    assert result["order_costs"][0]["cost_cents"]==600
    old_gap=next(r for r in result["exceptions"] if r["code"]=="inventory_purchase_cost_unconfirmed")
    assert old_gap["blocking"] is False and old_gap["superseded_by_cost_version"]=="confirmed-cost"
