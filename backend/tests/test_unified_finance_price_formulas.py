import pytest

from app.services.unified_finance_price_formulas import build_price_rows, expected_price_values


class Calc:
    batch = "B"
    def base_row(self, item):
        return {"记录编号": self.batch + ":" + item["id"], "订单编号": item.get("order_id", ""), "批次": self.batch}


def unit(identity, price, quantity, total):
    return {"id": identity, "unit_amount_cents": price, "quantity_numerator": quantity,
            "quantity_denominator": 1, "amount_cents": total, "operand_ids": []}


def test_price_formulas_use_unit_operands_and_flatten_multi_level_child_totals():
    facts = [unit("a", 100, 2, 200), unit("b", 500, 3, 1500),
             {"id": "child", "operand_ids": ["a", "b"], "amount_cents": 1700},
             {"id": "main", "operand_ids": ["child"], "amount_cents": 1700}]
    calc = Calc()
    rows = build_price_rows(calc, {}, {"normalized": {"price_formula_rows": facts}})["calculation_07"]
    main = next(r for r in rows if r["原标识"] == "main")
    assert main["依赖编号"] == "|a|b|"
    assert "核算分" not in main  # Feishu must calculate, not copy Python's answer.
    assert expected_price_values(calc, {})["calculation_07"]["B:main"]["核算分"] == 1700


def test_missing_unit_is_gated_unknown_not_a_known_zero():
    calc = Calc()
    rows = build_price_rows(calc, {}, {"normalized": {"price_formula_rows": [unit("a", None, 2, None)]}})["calculation_07"]
    assert rows[0]["单价分"] == 0 and rows[0]["输入已知"] == 0
    assert expected_price_values(calc, {})["calculation_07"]["B:a"]["核算分"] is None


@pytest.mark.parametrize("facts,error", [
    ([unit("a", 100, 2, 999)], "disagrees"),
    ([unit("a", True, 2, 2)], "exact_integer"),
    ([unit("a", 100, 2, 200), unit("a", 100, 2, 200)], "duplicate"),
    ([{"id": "a", "operand_ids": ["b"]}, {"id": "b", "operand_ids": ["a"]}], "cyclic"),
    ([unit("a", 100, 2, 200), {"id": "b", "operand_ids": ["a"]},
      {"id": "c", "operand_ids": ["a", "b"]}], "overlapping"),
])
def test_invalid_price_formulas_cannot_be_published(facts, error):
    with pytest.raises(ValueError, match=error):
        build_price_rows(Calc(), {}, {"normalized": {"price_formula_rows": facts}})


def test_safe_final_answer_does_not_make_unsafe_intermediate_product_valid():
    fact = unit("a", 2**52, 4, 2**52)
    fact["quantity_denominator"] = 4
    with pytest.raises(ValueError, match="exact_integer"):
        build_price_rows(Calc(), {}, {"normalized": {"price_formula_rows": [fact]}})


def test_feishu_fifteen_digit_input_boundary_is_stricter_than_javascript():
    limit = 999_999_999_999_999
    calc = Calc()
    build_price_rows(calc, {}, {"normalized": {"price_formula_rows": [unit("a", limit, 1, limit)]}})
    assert expected_price_values(calc, {})["calculation_07"]["B:a"]["核算分"] == limit
    with pytest.raises(ValueError, match="exact_integer"):
        build_price_rows(Calc(), {}, {"normalized": {"price_formula_rows": [unit("b", limit + 1, 1, limit + 1)]}})
    fact = unit("c", limit, 2, limit)
    fact["quantity_denominator"] = 2
    with pytest.raises(ValueError, match="exact_integer"):
        build_price_rows(Calc(), {}, {"normalized": {"price_formula_rows": [fact]}})
