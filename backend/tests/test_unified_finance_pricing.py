from copy import deepcopy
from decimal import Decimal

import pytest

from app.services.unified_finance_pricing import (
    money_cents, normalize_parts_override, positive_quantity, resolve_order_pricing,
)


@pytest.mark.parametrize("value", [True, False, "NaN", "Infinity", "-Infinity", "bad", "1e100", []])
def test_non_money_never_becomes_zero(value):
    with pytest.raises(ValueError):
        money_cents(value)


@pytest.mark.parametrize("value,expected", [(None, None), ("", None), ("0", 0),
    ("0.005", 1), ("-0.005", -1), (Decimal("522.80"), 52280), ("14.999", 1500)])
def test_money_is_exact_half_up_fen(value, expected):
    assert money_cents(value) == expected


def test_manual_override_flags_and_exclusions_do_not_become_costs():
    source = {"3M胶": 9.3, "静音棉": 3.5, "parts_total_confirmed": True,
              "confirmed_rock_slab_cost": 510, "factory_aftersales_deduction_excluded": 100}
    before = deepcopy(source)
    result = normalize_parts_override(source)
    assert sum(result["amounts_cents"].values()) == 52280
    assert result["metadata"]["parts_total_confirmed"] is True
    assert result["metadata"]["factory_aftersales_deduction_excluded"] == 100
    assert source == before


@pytest.mark.parametrize("qty", [None, 0, -1, True, "1.5", "bad"])
def test_unknown_quantity_is_not_assumed_one(qty):
    assert positive_quantity(qty) is None


def test_exact_dated_version_wins_over_current_and_sibling_price():
    source = {"tables": {"pricing_sku_version": [
        {"id": 1, "sku_code": "AC-1007", "period_start": "2026-01-01",
         "period_end": "2026-06-01", "external_parts_cost": "55"}],
        "pricing_sku": [{"id": 2, "sku_code": "AC-1007", "external_parts_cost": "75", "updated_at": "2026-06-01"},
                        {"id": 3, "sku_code": "AC-1008", "external_parts_cost": "999", "updated_at": "2025-01-01"}]}}
    result = resolve_order_pricing({"order_no": "1", "sku_code": "AC-1007", "qty": 2,
                                    "order_date": "2026-05-01"}, source)
    assert result["status"] == "historical"
    assert result["unit_components_cents"]["parts"] == 5500
    assert result["quantity"] == 2


def test_future_price_cannot_rewrite_historical_cost():
    result = resolve_order_pricing({"order_no": "1", "sku_code": "A", "qty": 1,
        "order_date": "2026-01-01", "est_parts": "55"}, {"tables": {
        "pricing_sku": [{"id": 2, "sku_code": "A", "external_parts_cost": "75", "updated_at": "2026-06-01"}]}})
    assert result["status"] == "unresolved"
    assert result["stored_estimates"]["est_parts"] == "55"


def test_overlapping_price_versions_are_a_conflict():
    version = {"id": 1, "sku_code": "A", "period_start": "2026-01-01", "period_end": "2026-06-01", "wood_cost": "20"}
    result = resolve_order_pricing({"order_no": "1", "sku_code": "A", "qty": 1, "order_date": "2026-03-01"},
        {"tables": {"pricing_sku_version": [version, dict(version, id=2)]}})
    assert result["status"] == "unresolved"
    assert "overlapping_price_versions" in result["issues"]


def test_exact_current_row_only_after_last_change():
    result = resolve_order_pricing({"order_no": "1", "sku_code": "A", "qty": 1, "order_date": "2026-03-01"},
        {"tables": {"pricing_sku": [{"id": 1, "sku_code": "A", "updated_at": "2026-02-01", "wood_cost": "20"}]}})
    assert result["status"] == "current_dated"
    assert result["unit_components_cents"]["wood"] == 2000


def test_real_child_lines_replace_duplicate_parent_summary_and_each_sku_is_costed():
    source = {"tables": {"order_details": [
        {"id": 1, "order_no": "MAIN", "sub_order_no": "MAIN", "source": "import", "amount": "300", "qty": 1},
        {"id": 2, "order_no": "MAIN", "sub_order_no": "SUB1", "source": "import", "amount": "100", "qty": 1, "sku_code": "A"},
        {"id": 3, "order_no": "MAIN", "sub_order_no": "SUB2", "source": "import", "amount": "200", "qty": 2, "sku_code": "B"}],
        "pricing_sku": [dict(id=i, sku_code=sku, updated_at="2026-01-01", wood_cost=value,
            external_parts_cost="0", packaging_cost="0", logistics_cost="0", install_cost="0", physical_cost=value)
            for i, sku, value in [(1, "A", "10"), (2, "B", "20")]]}}
    result = resolve_order_pricing({"order_no": "MAIN", "sku_code": "B", "qty": 1,
        "paid_amount": "300", "order_date": "2026-05-01"}, source)
    assert result["status"] == "composed_children"
    assert result["unit_components_cents"]["wood"] == 5000
    assert result["item_quantity"] == 3
    composed = next(r for r in result["formula_rows"] if r["id"] == "price:MAIN:wood")
    assert composed["operand_ids"] == ["price:SUB1:wood", "price:SUB2:wood"]


def test_child_line_without_sku_never_falls_back_to_parent_sku():
    result = resolve_order_pricing({"order_no": "MAIN", "sku_code": "A", "qty": 1,
        "paid_amount": "100", "order_date": "2026-05-01"}, {"tables": {
        "order_details": [{"order_no": "MAIN", "sub_order_no": "SUB", "source": "import", "amount": "100", "qty": 1}],
        "pricing_sku": [{"sku_code": "A", "updated_at": "2026-01-01", "wood_cost": "1"}]}})
    assert result["status"] == "unresolved"
    assert "child_product_version_unproven" in result["issues"]


def test_platform_link_quantity_cannot_multiply_a_proven_single_product_total_by_3200():
    row = {"sku_code": "A", "updated_at": "2026-01-01", "wood_cost": "1350", "external_parts_cost": "232.8",
        "packaging_cost": "180", "logistics_cost": "300", "install_cost": "80", "physical_cost": "2142.8"}
    order = {"order_no": "O", "sku_code": "A", "order_date": "2026-07-08", "qty": 3200,
        "theoretical_cost": "2142.8", "wood_cost_est": "1350", "est_parts": "232.8", "est_packing": "180",
        "est_logistics": "300", "est_install": "80"}
    result = resolve_order_pricing(order, {"tables": {"pricing_sku": [row]}})
    assert result["status"] == "unresolved"
    assert result["proposed_quantity"] == 3200
    assert result["quantity"] is None and result["formula_rows"] == []
    assert "quantity_conflicts_with_saved_whole_product_cost" in result["issues"]

def _composite_case():
    from app.services.unified_finance_pricing import composite_reserve
    parent = dict(order_no="P", platform="test", order_date="2026-11-08", sku_code="table",
                  qty=1, paid_amount=3500)
    peers = [dict(parent, order_no=str(i), status="signed", order_date="2026-10-10",
                  theoretical_cost=2028, wood_cost_est=1600, est_parts=128,
                  est_packing=150, est_logistics=150, est_install=0) for i in range(3)]
    lines = [dict(order_no=o["order_no"], source="import", sku_name="A", sku_code="table",
                  sub_order_no="T", qty=1, amount=3000) for o in [parent, *peers]]
    lines.append(dict(order_no="P", source="import", sku_code="chair", qty=1, amount=500, sub_order_no="C"))
    row = dict(id=7, product_code="P1", sku_code="chair", wood_cost=465, physical_cost=465,
               updated_at="2026-10-28")
    tables = dict(pricing_sku=[row], orders=peers, order_details=lines,
                  purchased_products=[{"product_code":"P1"}])
    def evaluate():
        return composite_reserve(parent, resolve_order_pricing(parent, tables), tables)
    assert evaluate()["amount_cents"] == 249300
    tables["pricing_sku_version"] = [dict(row, id=9, period_start="2026-10-28", period_end="2027-01-01")]
    row.update(updated_at="2027-01-01", wood_cost=550, physical_cost=550)
    return tables, evaluate


def test_closed_catalogue_interval_keeps_original_chair_amount():
    tables, evaluate = _composite_case()
    result = evaluate()
    assert (result["amount_cents"], result["whole_purchase_version"]) == (249300, "9")
    tables["pricing_sku_version"][0]["period_start"] = "2026-11-08"
    assert evaluate()["whole_purchase_cents"] == 46500


@pytest.mark.parametrize("change", [
    {"id": None}, {"period_end":"2026-11-08"}, {"product_code":"P2"},
    {"external_parts_cost":"bad"}, {"external_parts_cost":10}, {"physical_cost":0},
])
def test_invalid_historical_composite_never_falls_forward(change):
    tables, evaluate = _composite_case()
    tables["pricing_sku_version"][0].update(change)
    assert evaluate() is None


def test_overlapping_chair_history_or_changed_identity_requires_review():
    tables, evaluate = _composite_case()
    versions = tables["pricing_sku_version"]
    versions.append(dict(versions[0], id=10))
    assert evaluate() is None
    versions.pop()
    tables["pricing_sku"][0]["product_code"] = "reused"
    assert evaluate() is None
