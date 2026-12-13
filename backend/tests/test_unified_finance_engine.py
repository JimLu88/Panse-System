"""Financial counterexamples, not database or production reconciliation claims."""
import copy

import pytest

from app.services.unified_finance_engine import (
    MAX_EXACT_INTEGER, _Calculation, build_formula_plan, calculate, digest, half_up_ratio,
    validate_publication, verify_result_values,
)


def snapshot(**facts):
    return {"batch_id": "case-1", "as_of": "2026-12-03", "months": ["2026-11", "2026-12"],
            "source_version": "source-1", "formula_version": "rules-1", "normalized": facts}


def order(identity="o1", gross=20000, month="2026-11"):
    return {"id": identity, "month": month, "gross_cents": gross}


def component(identity="c1", estimate=10000, quantity=1, actuals=None, **extra):
    return {"id": identity, "order_id": "o1", "month": "2026-11", "category": "材料",
            "quantity": quantity, "estimate_cents": estimate, "actuals": actuals or [], **extra}


def actual(identity="a1", amount=4000, start=0, quantity=1, final=True):
    return {"id": identity, "start": start, "quantity": quantity, "amount_cents": amount,
            "final": final, "evidence": "invoice-1"}


def account(identity="bank", balance=10000, opening=None):
    result = {"id": identity, "kind": "cash", "as_of": "2026-12-03",
              "balance_cents": balance, "available_cents": balance}
    if opening is not None:
        result.update(opening_cents=opening, opening_date="2026-11-01")
    return result


def cash(identity="cash1", amount=-10000, account_id="bank", **extra):
    return {"id": identity, "date": "2026-11-20", "account_id": account_id,
            "amount_cents": amount, "kind": "expense", **extra}


def payment(identity="p1", cash_id="cash1", refunds=None):
    return {"id": identity, "cash_event_id": cash_id, "refund_cash_event_ids": refunds or []}


def allocation(identity="l1", payment_id="p1", component_id="c1", amount=4000, **extra):
    return {"id": identity, "payment_id": payment_id, "component_id": component_id,
            "amount_cents": amount, **extra}


def receipt(identity="rec1", order_id="o1", received=20000, fee=0, **extra):
    return {"id": identity, "order_id": order_id, "received_cents": received,
            "settlement_fee_cents": fee, "evidence": "official-settlement", **extra}


def row(result, table="components", identity=None):
    rows = result["datasets"][table]
    return next(value for value in rows if value["id"] == identity) if identity else rows[0]


def codes(result):
    return {item["code"] for item in result["datasets"]["exceptions"]}


def test_actual_partial_coverage_keeps_second_glass_estimate():
    value = snapshot(orders=[order()], components=[component(quantity=2, actuals=[actual()])])
    result = calculate(value)
    assert row(result)["cost_cents"] == 9000  # one glass 40 actual, other 50 estimate
    assert row(result)["actual_cents"] == 4000
    assert row(result)["reserve_cents"] == 5000
    assert result["totals"]["profit_cents"] == 11000
    assert len(result["formula_rows"]) == 2


def test_nonfinal_actual_does_not_release_estimate_and_can_exceed_it():
    value = snapshot(orders=[order()], components=[component(actuals=[actual(final=False)])])
    assert row(calculate(value))["cost_cents"] == 10000
    value["normalized"]["components"][0]["actuals"][0]["amount_cents"] = 25000
    result = calculate(value)
    assert row(result)["cost_cents"] == 25000
    assert result["totals"]["profit_cents"] == -5000  # never capped at sale/85 percent


def test_installments_accumulate_and_final_only_releases_covered_range():
    acts = [actual("first", 1000, final=False), actual("last", 2500)]
    result = calculate(snapshot(orders=[order()], components=[component(quantity=2, actuals=acts)]))
    assert row(result)["actual_cents"] == 3500
    assert row(result)["cost_cents"] == 8500
    assert result["formula_rows"][0]["actual_amounts_cents"] == [1000, 2500]


def test_partially_overlapping_actual_ranges_block_without_choosing_one():
    acts = [actual("a", 5000, 0, 2), actual("b", 6000, 1, 2)]
    result = calculate(snapshot(orders=[order()], components=[component(quantity=3, actuals=acts)]))
    assert row(result)["cost_cents"] is None
    assert result["totals"]["profit_cents"] is None
    assert not result["can_publish"]


def test_deterministic_remainder_preserves_total_estimate():
    acts = [actual("middle", 3, 1, 1, final=False)]
    result = calculate(snapshot(orders=[order()], components=[component(estimate=11, quantity=3, actuals=acts)]))
    assert [r["estimate_cents"] for r in result["formula_rows"]] == [4, 4, 3]
    assert row(result)["cost_cents"] == 11


def test_large_quantity_does_not_expand_to_per_unit_rows():
    result = calculate(snapshot(orders=[order()], components=[component(estimate=1_000_000, quantity=1_000_000)]))
    assert len(result["formula_rows"]) == 1
    assert row(result)["cost_cents"] == 1_000_000


def test_fixed_annual_expense_divides_full_period_even_querying_only_one_month():
    fixed = {"id": "rent", "start_month": "2026-01", "end_month": "2026-12",
             "frequency": "total", "amount_cents": 4_000_000, "category": "房租"}
    value = snapshot(fixed_expenses=[fixed])
    value["months"] = [f"2026-{m:02d}" for m in range(1, 13)]
    result = calculate(value)
    months = result["datasets"]["months"]
    assert [r["period_cost_cents"] for r in months] == [333333] * 11 + [333337]
    assert result["totals"]["cost_cents"] == 4_000_000
    assert [r["fixed_cost_cents"] for r in months] == [333333] * 11 + [333337]
    assert all(r["confirmed_cents"] + r["estimated_cents"] == r["cost_cents"] for r in months)
    value["months"] = ["2026-12"]
    december = calculate(value)
    assert december["totals"]["cost_cents"] == 333337
    last = next(r for r in december["formula_rows"] if r["month"] == "2026-12")
    assert (last["estimate_numerator"], last["estimate_denominator"], last["estimate_is_last"]) == (4_000_000, 12, True)


def test_monthly_fixed_expense_is_full_amount_in_current_partial_month():
    fixed = {"id": "salary", "start_month": "2026-11", "end_month": "2026-12",
             "frequency": "monthly", "amount_cents": 100000, "category": "人工"}
    result = calculate(snapshot(fixed_expenses=[fixed]))
    assert [r["period_cost_cents"] for r in result["datasets"]["months"]] == [100000, 100000]


def test_duplicate_identical_facts_and_repeated_calculation_do_not_duplicate_money():
    o, c = order(), component(actuals=[actual(), actual()])
    value = snapshot(orders=[o, copy.deepcopy(o)], components=[c, copy.deepcopy(c)])
    original = copy.deepcopy(value)
    first, second = calculate(value), calculate(value)
    assert value == original
    assert first == second
    assert first["totals"]["cost_cents"] == 4000
    assert len(first["datasets"]["orders"]) == 1


def test_conflicting_duplicate_cost_is_unknown_not_arbitrarily_selected():
    value = snapshot(orders=[order()], components=[component(), component(estimate=12000)])
    result = calculate(value)
    assert "conflicting_identity" in codes(result)
    assert result["totals"]["cost_cents"] is None
    assert row(result, "months", "2026-11")["cost_cents"] is None
    assert row(result, "months", "2026-12")["cost_cents"] == 0


def test_conflicting_actual_identity_blocks_component():
    result = calculate(snapshot(orders=[order()], components=[component(actuals=[actual(), actual(amount=5000)])]))
    assert "conflicting_identity" in codes(result)
    assert row(result)["cost_cents"] is None


def test_same_actual_event_cannot_pay_for_two_components():
    result = calculate(snapshot(orders=[order()], components=[component("c1", actuals=[actual()]), component("c2", actuals=[actual()])]))
    assert all(r["cost_cents"] is None for r in result["datasets"]["components"])
    assert not result["can_publish"]


def test_actual_cost_does_not_imply_paid():
    result = calculate(snapshot(orders=[order()], components=[component(actuals=[actual()])]))
    assert row(result)["paid_cents"] == 0
    assert row(result)["outstanding_cents"] == 4000


def test_one_payment_can_cover_many_components_without_changing_profit():
    value = snapshot(orders=[order()], components=[component("wood", 5000), component("ship", 3000)],
                     accounts=[account()], cash_events=[cash(amount=-8000)], payments=[payment()],
                     allocations=[allocation("woodpay", component_id="wood", amount=5000),
                                  allocation("shippay", component_id="ship", amount=3000)])
    result = calculate(value)
    assert result["totals"]["profit_cents"] == 12000
    assert result["totals"]["outstanding_cents"] == 0
    assert result["totals"]["unallocated_payment_cents"] == 0


def test_many_payments_cover_one_component_and_extra_remains_prepayment():
    value = snapshot(orders=[order()], components=[component()], accounts=[account()],
                     cash_events=[cash("first", -6000), cash("second", -6000)],
                     payments=[payment("p1", "first"), payment("p2", "second")],
                     allocations=[allocation("a", "p1", amount=6000), allocation("b", "p2", amount=4000)])
    result = calculate(value)
    assert row(result)["paid_cents"] == 10000
    assert row(result)["outstanding_cents"] == 0
    assert result["totals"]["unallocated_payment_cents"] == 2000
    assert result["totals"]["cost_cents"] == 10000


@pytest.mark.parametrize("amount,code", [(11000, "component_overallocated"), (13000, "payment_overallocated")])
def test_overallocations_do_not_create_negative_outstanding(amount, code):
    value = snapshot(orders=[order()], components=[component()], accounts=[account()],
                     cash_events=[cash(amount=-12000)], payments=[payment()],
                     allocations=[allocation(amount=amount)])
    result = calculate(value)
    assert code in codes(result)
    assert row(result)["outstanding_cents"] is None
    assert not result["can_publish"]


def test_refunded_payment_needs_reversal_but_does_not_change_incurred_cost():
    value = snapshot(orders=[order()], components=[component()], accounts=[account()],
                     cash_events=[cash(), cash("refund", 3000)], payments=[payment(refunds=["refund"])],
                     allocations=[allocation("original", amount=10000),
                                  allocation("reversal", amount=-3000, reverses_id="original")])
    result = calculate(value)
    assert row(result)["paid_cents"] == 7000
    assert row(result)["outstanding_cents"] == 3000
    assert result["totals"]["cost_cents"] == 10000


@pytest.mark.parametrize("reversal", [
    allocation("bad", amount=-3000),
    allocation("bad", amount=-11000, reverses_id="original"),
    allocation("bad", component_id="c2", amount=-3000, reverses_id="original"),
])
def test_reversal_requires_same_original_and_cannot_exceed_it(reversal):
    result = calculate(snapshot(orders=[order()], components=[component(), component("c2")],
                                accounts=[account()], cash_events=[cash()], payments=[payment()],
                                allocations=[allocation("original", amount=10000), reversal]))
    assert "invalid_allocation" in codes(result)
    assert not result["can_publish"]


def test_full_order_refund_preserves_incurred_cost():
    result = calculate(snapshot(orders=[order()], components=[component(actuals=[actual()])],
                                refunds=[{"id": "r1", "order_id": "o1", "month": "2026-11", "amount_cents": 20000}]))
    assert row(result, "orders")["revenue_cents"] == 0
    assert result["totals"]["profit_cents"] == -4000


def test_refund_over_original_revenue_blocks():
    result = calculate(snapshot(orders=[order()], refunds=[{"id": "r1", "order_id": "o1", "month": "2026-11", "amount_cents": 20001}]))
    assert "refund_exceeds_revenue" in codes(result)
    assert result["totals"]["profit_cents"] is None


def test_monthly_sum_is_only_total_profit_source_across_refund_cost_and_payment_months():
    result = calculate(snapshot(orders=[order()], components=[component(month="2026-12")],
                                refunds=[{"id": "r", "order_id": "o1", "month": "2026-12", "amount_cents": 5000}],
                                accounts=[account()], cash_events=[cash(date="2026-12-01")],
                                payments=[payment()], allocations=[allocation(amount=10000)]))
    months = result["datasets"]["months"]
    assert [m["profit_cents"] for m in months] == [20000, -15000]
    assert result["totals"]["profit_cents"] == sum(m["profit_cents"] for m in months) == 5000


def test_internal_transfer_changes_each_balance_without_creating_cost_and_fee_is_separate():
    events = [cash("out", -10000, "corporate", kind="internal_transfer", transfer_id="t1"),
              cash("in", 10000, "main", kind="internal_transfer", transfer_id="t1"),
              cash("fee", -100, "corporate")]
    result = calculate(snapshot(accounts=[account("corporate", 9900, 20000), account("main", 15000, 5000)],
                                cash_events=events, components=[component("fee", 100, order_id=None)]))
    assert result["totals"]["balance_cents"] == 24900
    assert result["totals"]["profit_cents"] == -100
    assert all(check["passed"] for check in result["datasets"]["checks"])


def test_balance_snapshot_is_not_added_to_historical_flows_again():
    result = calculate(snapshot(accounts=[account(balance=8000, opening=10000)], cash_events=[cash(amount=-2000)]))
    assert result["totals"]["balance_cents"] == 8000
    assert row(result, "accounts")["rollforward_cents"] == 8000


def test_opening_date_boundary_not_recounted_and_later_events_not_used():
    value = snapshot(accounts=[account(balance=10000, opening=10000)], cash_events=[cash(date="2026-11-01")])
    assert row(calculate(value), "accounts")["rollforward_difference_cents"] == 0


def test_unpaired_transfer_is_specific_exception_not_an_expense():
    value = snapshot(accounts=[account()], cash_events=[cash(kind="internal_transfer", transfer_id="missing-other-side")])
    result = calculate(value)
    assert "unpaired_transfer" in codes(result)
    assert result["totals"]["cost_cents"] == 0


def test_balance_rollforward_difference_blocks_publication():
    result = calculate(snapshot(accounts=[account(balance=9000, opening=10000)], cash_events=[cash(amount=-2000)]))
    assert "account_rollforward_difference" in codes(result)
    assert row(result, "accounts")["rollforward_difference_cents"] == 1000


def test_stale_balance_and_unknown_availability_remain_visible():
    acc = account()
    acc.update(as_of="2026-11-26", available_cents=None)
    result = calculate(snapshot(accounts=[acc]))
    assert {"stale_account_balance", "unknown_available_cash"}.issubset(codes(result))
    assert result["totals"]["available_cents"] is None
    assert row(result, "accounts")["as_of"] == "2026-11-26"


def budget(uses=None, refunds=None):
    return {"id": "b1", "order_id": "o1", "month": "2026-11", "category": "售后",
            "fund_cash_event_ids": ["fund"], "refund_cash_event_ids": refunds or [], "uses": uses or []}


def test_red_packet_funding_is_conservative_cost_but_never_future_cash_again():
    result = calculate(snapshot(orders=[order()], accounts=[account()], cash_events=[cash("fund")], budgets=[budget()]))
    assert row(result, "budgets")["asset_cents"] == 10000
    assert row(result, "budgets")["reserve_cents"] == 10000
    assert result["totals"]["cost_cents"] == 10000
    assert result["totals"]["future_cash_reserve_cents"] == 0


def test_red_packet_100_funded_70_used_30_returned_has_only_70_cost_and_cash_out():
    use = {"id": "u1", "month": "2026-12", "amount_cents": 7000, "evidence": "official-use"}
    events = [cash("fund"), cash("return", 3000, date="2026-12-01")]
    result = calculate(snapshot(orders=[order()], accounts=[account()], cash_events=events,
                                budgets=[budget([use], ["return"])]))
    b = row(result, "budgets")
    assert (b["asset_cents"], b["reserve_cents"], b["cost_cents"]) == (0, 0, 7000)
    assert result["totals"]["cost_cents"] == 7000
    assert result["totals"]["future_cash_reserve_cents"] == 0
    assert sum(e["amount_cents"] for e in result["datasets"]["cash_events"]) == -7000
    reserve_row = next(r for r in result["formula_rows"] if r["component_id"].endswith(":reserve"))
    assert reserve_row["fund_amounts_cents"] == [10000]
    assert reserve_row["use_amounts_cents"] == [7000]
    assert reserve_row["refund_amounts_cents"] == [3000]


def test_budget_overspending_and_duplicate_cash_claims_block():
    use = {"id": "u1", "month": "2026-11", "amount_cents": 10001, "evidence": "proof"}
    value = snapshot(orders=[order()], accounts=[account()], cash_events=[cash("fund")], budgets=[budget([use])])
    assert "invalid_budget" in codes(calculate(value))
    value["normalized"]["budgets"] = [budget()]
    value["normalized"]["payments"] = [payment(cash_id="fund")]
    assert "invalid_payment" in codes(calculate(value))


def test_unrelated_broken_allocation_cannot_reserve_already_funded_budget_again():
    result = calculate(snapshot(orders=[order()], accounts=[account()], cash_events=[cash("fund")],
                                budgets=[budget()], allocations=[allocation(payment_id="missing", component_id="missing")]))
    assert "invalid_allocation" in codes(result)
    assert row(result)["outstanding_cents"] == 0
    assert row(result)["paid_cents"] == 10000
    assert result["totals"]["future_cash_reserve_cents"] is None


def test_missing_estimate_uses_higher_conservative_value_until_confirmed():
    value = snapshot(orders=[order()], components=[component(estimate=None, conservative_cents=12000)])
    assert row(calculate(value))["cost_cents"] == 12000
    value["normalized"]["components"][0]["estimate_cents"] = 10000
    assert row(calculate(value))["cost_cents"] == 12000
    value["normalized"]["components"][0]["actuals"] = [actual()]
    assert row(calculate(value))["cost_cents"] == 4000


def test_missing_all_estimates_does_not_hide_other_valid_costs():
    result = calculate(snapshot(orders=[order()], components=[component("bad", None), component("good", 9000)]))
    assert row(result, identity="bad")["cost_cents"] is None
    assert row(result, identity="good")["cost_cents"] == 9000
    assert "missing_estimate" in codes(result)
    assert result["totals"]["profit_cents"] is None


def test_full_final_actual_can_be_known_without_any_estimate():
    result = calculate(snapshot(orders=[order()], receivables=[receipt()], components=[component(estimate=None, actuals=[actual()])]))
    assert row(result)["cost_cents"] == 4000
    assert result["can_publish"]


def test_gap_reserve_is_not_added_twice():
    gap = {"id": "g1", "code": "awaiting_bill", "message": "缺账单", "action": "补实际账单",
           "component_id": "c1", "reserve_cents": 10000, "blocking": False}
    result = calculate(snapshot(orders=[order()], receivables=[receipt()], components=[component()], gaps=[gap]))
    assert result["totals"]["cost_cents"] == 10000
    assert result["can_publish"]


def test_gap_cannot_claim_reserve_without_cost_component():
    gap = {"id": "g", "reserve_cents": 10000, "component_id": "missing", "blocking": False}
    result = calculate(snapshot(orders=[order()], gaps=[gap]))
    assert "invalid_gap_reserve" in codes(result)
    assert result["totals"]["profit_cents"] is None


@pytest.mark.parametrize("amount", [True, 123.0, "123", MAX_EXACT_INTEGER + 1, -1])
def test_invalid_money_never_coerced_or_zeroed(amount):
    result = calculate(snapshot(orders=[order()], components=[component(estimate=amount)]))
    assert row(result)["cost_cents"] is None
    assert not result["can_publish"]


@pytest.mark.parametrize("numerator,denominator,expected", [(1005, 10, 101), (-1005, 10, -101), (5, 2, 3), (-5, 2, -3), (4, 3, 1)])
def test_integer_half_up_avoids_feishu_binary_float_rounding(numerator, denominator, expected):
    assert half_up_ratio(numerator, denominator) == expected


def test_formula_plan_exposes_original_operands_and_mutually_exclusive_ranges():
    value = snapshot(orders=[order()], components=[component(quantity=3, actuals=[actual(start=1)])])
    plan = build_formula_plan(value)
    assert [(r["start"], r["quantity"]) for r in plan["rows"]] == [(0, 1), (1, 1), (2, 1)]
    assert all(r["estimate_total_cents"] == 10000 for r in plan["rows"])
    assert all(r["cost_formula"].startswith("IF(") for r in plan["rows"])
    assert plan["inputs"]["orders"][0]["gross_cents"] == 20000


def test_publication_requires_unchanged_source_notes_and_formula():
    value = snapshot(orders=[order()], receivables=[receipt()], components=[component()])
    result = calculate(value)
    assert validate_publication(result, value)["passed"]
    for field in ("source_version", "formula_version", "notes_version"):
        changed = copy.deepcopy(value)
        changed[field] = "changed"
        assert not validate_publication(result, changed)["passed"]


def test_publication_rejects_tampered_result_and_blocking_gap():
    value = snapshot(orders=[order()], components=[component()])
    result = calculate(value)
    result["totals"]["profit_cents"] += 1
    assert "result_tampered" in validate_publication(result, value)["reasons"]
    value["normalized"]["gaps"] = [{"id": "g", "message": "订单凭证缺失"}]
    assert not validate_publication(calculate(value), value)["passed"]


def test_verify_each_row_rejects_offsetting_cent_differences():
    result = calculate(snapshot(orders=[order()], components=[component("a"), component("b")]))
    observed = copy.deepcopy(result["datasets"])
    assert verify_result_values(result, observed)["passed"]
    observed["components"][0]["cost_cents"] += 1
    observed["components"][1]["cost_cents"] -= 1
    verification = verify_result_values(result, observed)
    assert verification["difference_count"] == 2
    assert not verification["passed"]


@pytest.mark.parametrize("kind", ["missing", "extra", "duplicate", "type"])
def test_verify_rejects_missing_extra_duplicate_or_coerced_rows(kind):
    result = calculate(snapshot(orders=[order()]))
    observed = copy.deepcopy(result["datasets"])
    if kind == "missing":
        observed["orders"] = []
    elif kind == "extra":
        extra = copy.deepcopy(observed["orders"][0]); extra["id"] = "extra"
        observed["orders"].append(extra)
    elif kind == "duplicate":
        observed["orders"].append(copy.deepcopy(observed["orders"][0]))
    else:
        observed["orders"][0]["gross_cents"] = 20000.0
    assert not verify_result_values(result, observed)["passed"]


def test_fully_refunded_order_never_adds_10110_37_receivable():
    result = calculate(snapshot(orders=[order(gross=1011037)],
        refunds=[{"id": "r", "order_id": "o1", "month": "2026-11", "amount_cents": 1011037}],
        receivables=[receipt(received=0)], accounts=[account()]))
    assert row(result, "receivables")["receivable_cents"] == 0
    assert result["totals"]["remaining_cash_cents"] == 10000


def test_full_refund_without_net_receipt_proof_does_not_invent_new_receivable():
    result = calculate(snapshot(orders=[order()], refunds=[{"id": "r", "order_id": "o1", "month": "2026-11", "amount_cents": 20000}]))
    assert row(result, "receivables")["receivable_cents"] == 0
    assert row(result, "receivables")["refund_due_cents"] is None
    assert result["totals"]["remaining_cash_cents"] is None


def test_settlement_net_receipt_and_withheld_fee_clear_both_receivable_and_future_fee():
    fee_component = component("platform", 2000, actuals=[actual(amount=2000)])
    rec = receipt(received=18000, fee=2000, settlement_allocations=[
        {"id": "withheld", "component_id": "platform", "amount_cents": 2000, "evidence": "settlement-fee-line"}])
    result = calculate(snapshot(orders=[order()], components=[fee_component], receivables=[rec], accounts=[account()]))
    assert row(result, "receivables")["receivable_cents"] == 0
    assert row(result)["paid_cents"] == 2000
    assert result["totals"]["future_cash_reserve_cents"] == 0
    assert result["totals"]["remaining_cash_cents"] == 10000
    assert result["totals"]["profit_cents"] == 18000
    assert result["can_publish"]


def test_unknown_settlement_fees_are_not_reported_as_underpaid_customer_money():
    result = calculate(snapshot(orders=[order()], receivables=[receipt(received=18000, fee=None)]))
    assert row(result, "receivables")["receivable_cents"] is None
    assert "missing_settlement_fee_evidence" in codes(result)
    assert row(result, "receivables")["refund_due_cents"] is None


@pytest.mark.parametrize("booked_refund,net_cash,expected_due", [
    (20000, 18000, 20000), (5000, 18000, 5000), (5000, 13000, 0), (20000, -2000, 0)])
def test_refund_cash_obligation_includes_fee_already_withheld(booked_refund, net_cash, expected_due):
    rec = receipt(received=net_cash, fee=2000, settlement_allocations=[
        {"id": "withheld", "component_id": "platform", "amount_cents": 2000, "evidence": "fee-line"}])
    result = calculate(snapshot(orders=[order()], accounts=[account(balance=18000)],
        components=[component("platform", 2000, actuals=[actual(amount=2000)])], receivables=[rec],
        refunds=[{"id": "refund", "order_id": "o1", "month": "2026-11", "amount_cents": booked_refund}]))
    assert row(result, "receivables")["refund_due_cents"] == expected_due
    assert result["totals"]["remaining_cash_cents"] == 18000 - expected_due
    assert result["can_publish"]


def test_full_refund_with_withheld_fee_accepts_negative_net_cash_without_false_receivable():
    fee = component("platform", 1678, actuals=[actual(amount=1678)])
    rec = receipt(received=-1678, fee=1678, settlement_allocations=[
        {"id": "withheld", "component_id": "platform", "amount_cents": 1678, "evidence": "settlement-fee-line"}])
    source = snapshot(orders=[order(gross=279694)], components=[fee], receivables=[rec],
        refunds=[{"id": "full-refund", "order_id": "o1", "month": "2026-11", "amount_cents": 279694}],
        accounts=[account()])
    result = calculate(source)
    assert row(result, "receivables")["received_cents"] == -1678
    assert row(result, "receivables")["receivable_cents"] == 0
    assert row(result, "receivables")["refund_due_cents"] == 0
    assert row(result)["outstanding_cents"] == 0
    assert result["totals"]["revenue_cents"] == 0
    assert result["totals"]["profit_cents"] == -1678
    assert result["can_publish"]


def test_negative_net_receipt_still_requires_evidence_and_nonnegative_fee():
    for rec in (receipt(received=-1678, evidence=""), receipt(received=-1678, fee=-1678)):
        result = calculate(snapshot(orders=[order()], receivables=[rec]))
        assert "invalid_receivable" in codes(result)
        assert not result["can_publish"]


def test_withheld_fee_without_expense_mapping_cannot_duplicate_future_outflow():
    result = calculate(snapshot(orders=[order()], components=[component("platform", 2000)],
                                receivables=[receipt(received=18000, fee=2000)], accounts=[account()]))
    assert "invalid_settlement_allocation" in codes(result)
    assert result["totals"]["future_cash_reserve_cents"] is None
    assert not result["can_publish"]


def test_paid_5200_is_not_reserved_again_and_old_packing_1060_stays_until_paid():
    result = calculate(snapshot(orders=[order(gross=1000000)], accounts=[account(balance=800000)],
        components=[component("wood", 520000, actuals=[actual(amount=520000)]), component("packing", 106000)],
        cash_events=[cash(amount=-520000)], payments=[payment()],
        allocations=[allocation(component_id="wood", amount=520000)],
        receivables=[receipt(received=1000000)]))
    assert row(result, identity="wood")["outstanding_cents"] == 0
    assert row(result, identity="packing")["outstanding_cents"] == 106000
    assert result["totals"]["remaining_cash_cents"] == 694000


def test_confirmed_paid_tax_is_removed_from_future_reserve_without_changing_expense():
    result = calculate(snapshot(accounts=[account(balance=100000)], components=[component("tax", 44932, order_id=None)],
        cash_events=[cash(amount=-44932)], payments=[payment()], allocations=[allocation(component_id="tax", amount=44932)]))
    assert result["totals"]["cost_cents"] == 44932
    assert result["totals"]["future_cash_reserve_cents"] == 0
    assert result["totals"]["remaining_cash_cents"] == 100000


def test_missing_account_snapshot_does_not_discard_real_cash_events():
    result = calculate(snapshot(cash_events=[cash()]))
    assert len(result["datasets"]["cash_events"]) == 1
    assert row(result, "accounts")["balance_cents"] is None
    assert "missing_account_snapshot" in codes(result)
    assert result["totals"]["remaining_cash_cents"] is None


def test_stale_known_available_balance_still_cannot_claim_current_cash():
    acc = account()
    acc["as_of"] = "2026-11-26"
    result = calculate(snapshot(accounts=[acc]))
    assert row(result, "accounts")["available_cents"] == 10000
    assert result["totals"]["available_cents"] is None


def test_net_receivable_plus_known_cash_minus_payables_is_distinct_from_profit():
    result = calculate(snapshot(orders=[order()], components=[component()], accounts=[account(balance=5000)],
                                receivables=[receipt(received=12000)]))
    assert result["totals"]["profit_cents"] == 10000
    assert result["totals"]["remaining_cash_cents"] == 5000 + 8000 - 10000 == 3000


def test_invalid_coupon_line_blocks_instead_of_crashing():
    bad = dict(receipt(), coupon_lines=[None])
    result = calculate(snapshot(orders=[order()], receivables=[bad]))
    assert any(e["code"] == "invalid_coupon_detail" for e in result["datasets"]["exceptions"])
    assert not result["can_publish"]


def test_malformed_receivable_identity_cannot_crash_other_valid_rows():
    result = calculate(snapshot(orders=[order()], receivables=[receipt(), receipt("bad", order_id=["o1"])]))
    assert "invalid_receivable_identity" in codes(result)
    assert row(result, "receivables")["receivable_cents"] == 0
    assert row(result, "orders")["revenue_cents"] == 20000
    assert not result["can_publish"]


def test_customer_overreceipt_creates_refund_liability_not_negative_receivable():
    result = calculate(snapshot(orders=[order()], accounts=[account(balance=22000)], receivables=[receipt(received=22000)]))
    assert row(result, "receivables")["receivable_cents"] == 0
    assert result["totals"]["refund_due_cents"] == 2000
    assert result["totals"]["remaining_cash_cents"] == 20000


def test_unsafe_aggregate_does_not_float_or_raise_uncaught_overflow():
    result = calculate(snapshot(orders=[order("a", MAX_EXACT_INTEGER), order("b", MAX_EXACT_INTEGER)]))
    assert "unsafe_integer_total" in codes(result)
    assert result["totals"]["revenue_cents"] is None


def test_cash_evidence_gap_does_not_erase_known_operating_income():
    result = calculate(snapshot(orders=[order()], components=[component()], cash_events=[cash(amount=True)]))
    assert "invalid_cash_event" in codes(result)
    assert result["totals"]["profit_cents"] == 10000
    assert not result["can_publish"]


def test_monthly_confirmed_plus_estimated_cost_equals_total_not_double_counted():
    result = calculate(snapshot(orders=[order()], components=[component(quantity=2, actuals=[actual()])]))
    monthly = row(result, "months", "2026-11")
    assert monthly["confirmed_cents"] == 4000
    assert monthly["estimated_cents"] == 5000
    assert monthly["cost_cents"] == 9000


def test_bad_refund_only_poisons_its_month_and_valid_months_keep_their_profit():
    result = calculate(snapshot(orders=[order("bad"), order("good", month="2026-12")],
        refunds=[{"id": "r", "order_id": "bad", "month": "2026-11", "amount_cents": 21000}]))
    assert row(result, "months", "2026-11")["profit_cents"] is None
    assert row(result, "months", "2026-12")["profit_cents"] == 20000
    assert row(result, "orders", "good")["profit_cents"] == 20000
    assert result["totals"]["profit_cents"] is None


def test_source_gap_month_is_not_applied_to_every_other_month():
    result = calculate(snapshot(orders=[order(month="2026-12")], gaps=[
        {"id": "missing", "code": "missing_order_receipt", "month": "2026-11", "message": "缺实付"}]))
    assert row(result, "months", "2026-11")["profit_cents"] is None
    assert row(result, "months", "2026-12")["profit_cents"] == 20000
    assert result["totals"]["receivable_cents"] is None
    assert result["totals"]["remaining_cash_cents"] is None


def test_missing_empty_dataset_is_still_incomplete_verification():
    result = calculate(snapshot(orders=[order()]))
    observed = copy.deepcopy(result["datasets"])
    del observed["budgets"]
    assert not verify_result_values(result, observed)["passed"]


def test_nested_boolean_cannot_impersonate_one_cent_in_verification():
    result = {"datasets": {"example": [{"id": "one", "proof": {"amount_cents": 1}}]}}
    observed = {"example": [{"id": "one", "proof": {"amount_cents": True}}]}
    assert not verify_result_values(result, observed)["passed"]


def test_calculation_keeps_raw_evidence_read_only_without_copying_it():
    class ReadOnlyRawDict(dict):
        def __deepcopy__(self, memo):
            raise AssertionError("raw source evidence must not be deep-copied")

    value = snapshot(orders=[order()], components=[component()])
    value["tables"] = ReadOnlyRawDict({"legacy": [{"id": 1, "source": ["original"]}]})
    value["source_datasets"] = ReadOnlyRawDict({"ledger": [{"amount": 123}]})
    original_hash = digest(value)
    result = calculate(value)
    assert digest(value) == result["input_hash"] == original_hash
    assert result["totals"]["profit_cents"] == 10000
    # Raw tables remain part of the signed input even though they are not copied.
    value["tables"]["legacy"][0]["source"].append("updated proof")
    updated = calculate(value)
    assert updated["input_hash"] != original_hash
    assert updated["totals"] == result["totals"]


def test_selective_copy_matches_full_copy_and_result_does_not_alias_source():
    proof = {"records": [{"id": "official-1"}]}
    value = snapshot(orders=[order()], components=[component(actuals=[actual()])],
                     receivables=[receipt(evidence=proof)], accounts=[account()])
    value.update(tables={"raw": [proof]}, source_datasets={"receipt": [proof]},
                 scope={"provenance": {"sources": ["erp"]}})
    original = copy.deepcopy(value)
    expected = _Calculation(copy.deepcopy(value)).run()
    result = calculate(value)
    assert result == expected
    assert value == original
    result["datasets"]["receivables"][0]["evidence"]["records"][0]["id"] = "edited result"
    result["formula_inputs"]["receivables"][0]["evidence"]["records"].append({"id": "added"})
    result["scope"]["provenance"]["sources"].append("edited result")
    assert value == original
    assert digest(value) == expected["input_hash"]


@pytest.mark.parametrize("normalized", [None, [], "invalid", False, {}, {"orders": "invalid"}])
def test_selective_copy_keeps_invalid_normalized_behavior(normalized):
    value = snapshot()
    value["normalized"] = normalized
    before = digest(value)
    assert calculate(value) == _Calculation(copy.deepcopy(value)).run()
    assert digest(value) == before


def test_selective_copy_does_not_add_missing_normalized_to_input_hash():
    value = snapshot()
    del value["normalized"]
    before = digest(value)
    result = calculate(value)
    assert result == _Calculation(copy.deepcopy(value)).run()
    assert result["input_hash"] == digest(value) == before
    assert "normalized" not in value
