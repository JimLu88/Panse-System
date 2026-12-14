import copy
import pytest

from app.services.unified_finance_engine import calculate
from app.services.unified_finance_formulas import FormulaCalculation
from app.services.unified_finance_formulas import MAIN_KNOWN_FLAGS
from app.services.unified_finance_formula_extensions import (
    KNOWN_FLAGS, budget_estimate_expression, build_extension_rows, expected_extension_values,
    install_extension_inputs, install_extensions,
)
from app.services.unified_finance_schema import SPECIAL
from tests.test_unified_finance_engine import (
    account, actual, allocation, budget, cash, component, order, payment, receipt, snapshot,
)


class Client:
    def __init__(self):
        self.state = {"tables": {key: {"table_id": key} for key in SPECIAL}}
        self._fields = {key: {} for key in SPECIAL}
        for key, specs in SPECIAL.items():
            for spec in specs:
                self.ensure_field(key, spec)

    def fields(self, key):
        return copy.deepcopy(self._fields[key])

    def ensure_field(self, key, spec):
        self._fields[key].setdefault(spec["field_name"],
                                    {**copy.deepcopy(spec), "field_id": f"{key}_{len(self._fields[key])}"})
        return self._fields[key][spec["field_name"]]

    def table_path(self, key):
        return key

    def request(self, method, path, *, json):
        key = path.split("/")[0]
        return {"field": self.ensure_field(key, json)}


def calculation():
    calc = FormulaCalculation(Client(), 42)
    install_extension_inputs(calc)
    calc.install()
    install_extensions(calc)
    return calc


def test_budget_formulas_use_original_funding_consumption_and_returns():
    use = {"id": "u1", "month": "2026-12", "amount_cents": 7000, "evidence": "official"}
    source = snapshot(orders=[order()], accounts=[account()], cash_events=[cash("fund"), cash("return", 3000)],
                      budgets=[budget([use], ["return"])], receivables=[receipt()])
    result = calculate(source)
    calc = calculation()
    rows = build_extension_rows(calc, result, source)
    assert sorted((r["事件类型"], r["事件金额分"]) for r in rows["foundation_14"]) == [
        ("fund", 10000), ("refund", 3000), ("use", 7000)]
    assert not any("预留分" in row for row in rows["calculation_08"])
    expr = budget_estimate_expression(calc)
    assert "foundation_14" in expr
    assert '="fund"' in expr and '="refund"' in expr and '="use"' in expr
    assert expr.count("-") == 2
    reserve = [r for r in rows["calculation_01"] if r["预算预留"]]
    assert len(reserve) == 1 and reserve[0]["预算编号"] == "b1"
    expected = expected_extension_values(calc, result)
    assert expected["calculation_08"]["42:b1"]["预算费用分"] == 7000
    assert expected["calculation_08"]["42:b1"]["未来现金分"] == 0


def test_budget_prepaid_obligations_use_same_cost_without_second_payment():
    source = snapshot(orders=[order()], accounts=[account()], cash_events=[cash("fund")], budgets=[budget()])
    calc = calculation(); result = calculate(source)
    rows = build_extension_rows(calc, result, source)
    obligations = [r for r in rows["calculation_06"] if r["类型"] == "应付"]
    assert all(r["预付已扣"] == 1 for r in obligations)
    expected = expected_extension_values(calc, result)
    assert expected["calculation_06"]["42:obligation:budget:b1:reserve"]["核算待付分"] == 0


def test_cash_forecast_formulas_use_snapshot_and_obligations_not_cumulative_historic_flows():
    source = snapshot(orders=[order()], accounts=[account(balance=8000)], components=[component()],
                      receivables=[receipt(received=12000)], cash_events=[cash(amount=-2000)])
    result = calculate(source); calc = calculation()
    rows = build_extension_rows(calc, result, source)
    assert rows["calculation_05"][0]["可用分"] == 8000
    assert rows["calculation_05"][0]["同日真实现金"] == 1
    expected = expected_extension_values(calc, result)["calculation_06"]["42:forecast-total"]
    assert expected["剩余流水分"] == 8000 + 8000 - 10000 == 6000
    formula = calc.formulas["calculation_06:可用合计分"]
    assert "calculation_05" in formula and "cash_events" not in formula


def test_settlement_fees_are_raw_operands_and_settle_expense_obligation_once():
    source = snapshot(orders=[order()], accounts=[account()], components=[component("platform", 2000)],
        receivables=[receipt(received=18000, fee=2000, settlement_allocations=[
            {"id": "settled", "component_id": "platform", "amount_cents": 2000, "evidence": "bill"}])])
    result = calculate(source); calc = calculation()
    rows = build_extension_rows(calc, result, source)
    assert rows["foundation_21"][0]["净到账分"] == 18000
    assert rows["foundation_21"][0]["实扣费用分"] == 2000
    assert rows["foundation_12"][0]["付款分"] == 2000
    expected = expected_extension_values(calc, result)["calculation_06"]
    assert expected["42:receivable:rec1"]["核算待收分"] == 0
    assert expected["42:obligation:platform"]["核算待付分"] == 0


def test_unknown_values_use_number_plus_known_flag_never_text_in_money_formula():
    source = snapshot(orders=[order()], accounts=[{**account(), "available_cents": None}], components=[component(estimate=None)])
    result = calculate(source); calc = calculation()
    rows = build_extension_rows(calc, result, source)
    assert rows["calculation_05"][0]["可用分"] == 0
    assert rows["calculation_05"][0]["可用已知"] == 0
    forecast = next(r for r in rows["calculation_06"] if r["类型"] == "现金预测")
    assert forecast["现金预测已知"] == 0
    assert expected_extension_values(calc, result)["calculation_06"]["42:forecast-total"]["剩余流水分"] is None
    assert KNOWN_FLAGS["calculation_06"]["剩余流水分"] == "现金预测已知"
    for key, expression in calc.formulas.items():
        if key.startswith(("calculation_05:", "calculation_06:", "calculation_08:")):
            assert "待核金额" not in expression


def test_negative_net_settlement_is_preserved_as_raw_feishu_operand():
    source = snapshot(orders=[order(gross=279694)], accounts=[account()],
        components=[component("platform", 1678, actuals=[actual(amount=1678)])],
        refunds=[{"id": "full-refund", "order_id": "o1", "month": "2026-11", "amount_cents": 279694}],
        receivables=[receipt(received=-1678, fee=1678, settlement_allocations=[
            {"id": "withheld", "component_id": "platform", "amount_cents": 1678, "evidence": "bill"}])])
    result = calculate(source); calc = calculation()
    rows = build_extension_rows(calc, result, source)
    assert rows["foundation_21"][0]["净到账分"] == -1678
    assert rows["foundation_21"][0]["实扣费用分"] == 1678
    expected = expected_extension_values(calc, result)["calculation_06"]
    assert expected["42:receivable:rec1"]["核算待收分"] == 0
    assert expected["42:obligation:platform"]["核算待付分"] == 0
    assert "MAX(" in calc.formulas["calculation_06:核算待收分"]


def test_fee_withheld_does_not_reduce_customer_cash_refund_obligation():
    source = snapshot(orders=[order()], accounts=[account(balance=18000)],
        components=[component("platform", 2000, actuals=[actual(amount=2000)])],
        refunds=[{"id": "full-refund", "order_id": "o1", "month": "2026-11", "amount_cents": 20000}],
        receivables=[receipt(received=18000, fee=2000, settlement_allocations=[
            {"id": "withheld", "component_id": "platform", "amount_cents": 2000, "evidence": "bill"}])])
    result = calculate(source); calc = calculation()
    rows = build_extension_rows(calc, result, source)
    expected = expected_extension_values(calc, result)["calculation_06"]
    assert rows["foundation_21"][0]["实扣费用分"] == 2000
    assert expected["42:receivable:rec1"]["核算待退分"] == 20000
    assert expected["42:forecast-total"]["剩余流水分"] == -2000
    formula = calc.formulas["calculation_06:核算待退分"]
    fee_field = calc.fields["foundation_21"]["实扣费用分"]["field_id"]
    assert f".$field[{fee_field}]" in formula


def test_old_balance_and_investments_are_not_current_cash():
    source = snapshot(accounts=[{**account("old"), "as_of": "2026-11-26"},
                                {**account("fund"), "kind": "investment"}])
    result = calculate(source); calc = calculation()
    rows = build_extension_rows(calc, result, source)
    assert all(r["同日真实现金"] == 0 for r in rows["calculation_05"])
    expected = expected_extension_values(calc, result)["calculation_05"]
    assert expected["42:old"]["当前可用核算分"] is None
    assert expected["42:fund"]["当前可用核算分"] == 0


def test_exact_price_component_link_is_carried_to_spreadsheet_not_inferred_by_name():
    source = snapshot(orders=[order()], components=[component(source_basis={"estimate_formula_id": "price:o1:parts"})])
    result = calculate(source); calc = calculation()
    rows = build_extension_rows(calc, result, source)
    assert rows["calculation_01"][0]["使用产品公式"] == 1
    assert rows["calculation_01"][0]["产品公式编号"] == "42:price:o1:parts"


def test_existing_generic_or_empty_tables_receive_required_join_metadata():
    client = Client()
    for key in ("foundation_14", "foundation_21", "calculation_05", "calculation_06", "calculation_08"):
        client._fields[key] = {}
    calc = FormulaCalculation(client, 42)
    install_extension_inputs(calc)
    calc.install()
    install_extensions(calc)
    assert "批次" in calc.fields["foundation_14"]
    assert "订单编号" in calc.fields["foundation_21"]
    assert "calculation_06:剩余流水分" in calc.formulas


def test_existing_wrong_operand_type_is_explicit_conflict_not_silently_adopted():
    client = Client()
    client._fields["foundation_14"]["事件金额分"]["type"] = 1
    calc = FormulaCalculation(client, 42)
    with pytest.raises(ValueError, match="extension_field_type_changed"):
        install_extension_inputs(calc)


def test_monthly_income_gap_has_own_flag_and_does_not_hide_rent_or_known_cost():
    source = snapshot(orders=[order("bad"), order("good", month="2026-12")],
        refunds=[{"id": "bad-refund", "order_id": "bad", "month": "2026-11", "amount_cents": 21000}],
        fixed_expenses=[{"id": "rent", "category": "房租", "start_month": "2026-11", "end_month": "2026-12",
                         "frequency": "monthly", "amount_cents": 333333}])
    result = calculate(source); calc = calculation()
    inputs = calc.write_inputs(result, write=False)
    november = next(r for r in inputs["calculation_04"]["records"] if r["月份"] == "2026-11")
    december = next(r for r in inputs["calculation_04"]["records"] if r["月份"] == "2026-12")
    assert november["收入依据已知"] == 0
    assert november["成本依据已知"] == november["房租依据已知"] == 1
    assert december["收入依据已知"] == 1
    expected = calc.expected_values(result)
    assert expected["calculation_04"]["42:2026-11"]["房租分"] == 333333
    assert expected["calculation_04"]["42:2026-11"]["实账分"] == 0
    assert expected["calculation_04"]["42:2026-11"]["保守预留分"] == 333333
    assert expected["calculation_04"]["42:2026-11"]["收入分"] is None


def test_readback_uses_income_flag_separately_and_compares_rent_and_reserve():
    source = snapshot(orders=[order()], components=[component(quantity=2, actuals=[actual()])],
        gaps=[{"id": "receipt-gap", "code": "missing_order_receipt", "month": "2026-11", "message": "缺收入"}])
    result = calculate(source); calc = calculation()
    expected = calc.expected_values(result)
    records = {}
    for table, rows in expected.items():
        records[table] = []
        for identity, values in rows.items():
            fields = {"记录编号": identity, "批次": "42"}
            for name, value in values.items():
                from app.services.unified_finance_calculation_center import FIELD_SCALES
                scale=FIELD_SCALES.get(table,{}).get(name,1)
                fields[name] = (("待核金额" if value is None else value / scale)
                                if scale!=1 else (0 if value is None else value))
                flag = MAIN_KNOWN_FLAGS.get(table, {}).get(name)
                if flag:
                    fields[flag] = int(value is not None)
            records[table].append({"fields": fields})
    calc.client.records = lambda key: records.get(key, [])
    assert calc.verify(result, attempts=1)["state"] == "passed"
    records["calculation_04"][0]["fields"]["房租分"] += 1
    assert calc.verify(result, attempts=1)["state"] == "failed"
