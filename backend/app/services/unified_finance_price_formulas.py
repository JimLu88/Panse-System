"""Independent product-price formulas in the existing Feishu calculation tab.

Only historical/current-dated unit operands and exact child-line composition
are inputs. Legacy order totals never serve as a price formula. Aggregates
depend on flattened leaf *base* amounts, avoiding formula dependency cycles.
Remote mutation is exclusively through the caller's owned ShadowFeishu client.
"""
from __future__ import annotations

from copy import deepcopy

from app.services.unified_finance_feishu import field, rounding_expression

TABLE = "calculation_07"
TEXT_FIELDS = ("内容/订单", "记录编号", "批次", "月份", "订单编号", "组件编号", "分类",
               "原标识", "运算", "依赖编号", "来源版本", "生效日期", "公式说明", "取整方式")
NUMBER_FIELDS = ("数量", "数量分母", "单价分", "输入已知", "依赖完整")


def install_price_formulas(calc):
    existing = calc.prepare_fields(TABLE)
    for spec in [field(n) for n in TEXT_FIELDS] + [field(n, 2, formatter="0") for n in NUMBER_FIELDS]:
        if spec["field_name"] not in existing:
            calc.ensure_input_field(TABLE, spec)
    r = lambda name: calc.ref(TABLE, name)
    product = f'({r("单价分")}*{r("数量")})'
    divisor = r('数量分母')
    whole, tail = f'INT({product}/{divisor})', f'MOD({product},{divisor})'
    even = f'({whole}+IF({tail}*2>{divisor},1,IF({tail}*2={divisor},MOD({whole},2),0)))'
    base = calc.formula(TABLE, "基础核算分", f'IF(AND({r("运算")}="unit",{r("输入已知")}=1),'
        f'IF({r("取整方式")}="ERP原舍入",{even},'
        f'{rounding_expression(r("单价分")+"*"+r("数量"),r("数量分母"))}),0)')
    condition = f'CONTAINTEXT({r("依赖编号")},"|"&{calc.ref(TABLE,"原标识",True)}&"|")'
    matches = [("批次", "批次")]
    count = calc.filtered(TABLE, "原标识", TABLE, matches, extra=[condition], function="COUNTA")
    known = calc.filtered(TABLE, "输入已知", TABLE, matches, extra=[condition])
    calc.formula(TABLE, "价格金额已知", f'IF({r("运算")}="unit",{r("输入已知")},'
        f'IF(AND({r("依赖完整")}=1,{count}>0,{known}={count}),1,0))')
    aggregate = calc.filtered(TABLE, "基础核算分", TABLE, matches, extra=[condition])
    calc.formula(TABLE, "核算分", f'IF({r("运算")}="unit",{base},{aggregate})')
    return {TABLE: ["基础核算分", "价格金额已知", "核算分"]}


def price_estimate_expression(calc):
    """Lookup a *calculated* product cost; caller supplies the version-bound ID.

    calculation_01.产品公式编号 must equal batch + ':' + price_formula_id.
    A coverage row still apportions this whole component total by quantity.
    """
    return calc.filtered(TABLE, "核算分", "calculation_01",
        [("批次", "批次"), ("记录编号", "产品公式编号")])


def price_estimate_known_expression(calc):
    matches = [("批次", "批次"), ("记录编号", "产品公式编号")]
    count = calc.filtered(TABLE, "记录编号", "calculation_01", matches, function="COUNTA")
    known = calc.filtered(TABLE, "价格金额已知", "calculation_01", matches)
    return f"IF(AND({count}=1,{known}=1),1,0)"


def _integer(value, *, positive=False):
    # Feishu NUMBER inputs preserve only 15 decimal digits (verified remotely).
    if type(value) is not int or abs(value) > 999_999_999_999_999 or (positive and value <= 0):
        raise ValueError("price_formula_operand_not_exact_integer")
    return value


def _half_up(numerator, denominator):
    q, remainder = divmod(abs(numerator), denominator)
    answer = q + int(remainder * 2 >= denominator)
    return _integer(answer if numerator >= 0 else -answer)


def build_price_rows(calc, result, snapshot):
    facts = snapshot.get("normalized", {}).get("price_formula_rows", [])
    indexed = {}
    for row in facts:
        identity = row.get("id")
        if not isinstance(identity, str) or not identity or "|" in identity:
            raise ValueError("invalid_price_formula_identity")
        if identity in indexed:
            raise ValueError("duplicate_price_formula_identity")
        indexed[identity] = row
    computed, flat, complete = {}, {}, {}

    def resolve(identity, trail):
        if identity in computed:
            return computed[identity]
        if identity in trail:
            raise ValueError("cyclic_price_formula")
        row = indexed.get(identity)
        if row is None:
            return None
        operands = row.get("operand_ids") or []
        if not operands:
            unit, qty, divisor = row.get("unit_amount_cents"), row.get("quantity_numerator"), row.get("quantity_denominator", 1)
            if unit is None or qty is None:
                value = None
            else:
                product = _integer(_integer(unit) * _integer(qty, positive=True))
                denominator = _integer(divisor, positive=True)
                if row.get('rounding_mode') == 'half_even':
                    q, remainder = divmod(abs(product), denominator)
                    value = _integer((q + int(remainder * 2 > denominator or
                        (remainder * 2 == denominator and q % 2))) * (-1 if product < 0 else 1))
                else:
                    value = _half_up(product, denominator)
            flat[identity] = [identity]
            complete[identity] = True
        else:
            if len(operands) != len(set(operands)):
                raise ValueError("duplicate_price_formula_operand")
            values = [resolve(key, trail | {identity}) for key in operands]
            leaves = [leaf for key in operands for leaf in flat.get(key, [])]
            if len(leaves) != len(set(leaves)):
                raise ValueError("overlapping_price_formula_operands")
            flat[identity] = leaves
            complete[identity] = all(key in indexed and complete.get(key, False) for key in operands)
            value = _integer(sum(values)) if all(v is not None for v in values) and complete[identity] else None
        supplied = row.get("amount_cents")
        if supplied is not None and _integer(supplied) != value:
            raise ValueError("price_formula_result_disagrees_with_original_operands:" + identity)
        computed[identity] = value
        return value

    rows, expected = [], {}
    for identity, item in sorted(indexed.items()):
        amount = resolve(identity, set())
        is_sum = bool(item.get("operand_ids"))
        row = calc.base_row(item)
        row.update({"原标识": identity, "运算": "sum" if is_sum else "unit",
                    "依赖编号": "|" + "|".join(flat.get(identity, [])) + "|" if is_sum else "",
                    "来源版本": str(item.get("source_version") or ""),
                    "生效日期": str(item.get("effective_on") or ""),
                    "公式说明": str(item.get("formula_description") or "原单价×数量/数量分母；组合项按依赖加总"),
                    "取整方式": 'ERP原舍入' if item.get('rounding_mode') == 'half_even' else '四舍五入',
                    "单价分": item.get("unit_amount_cents") or 0,
                    "数量": item.get("quantity_numerator") or 0,
                    "数量分母": item.get("quantity_denominator") or 1,
                    "输入已知": int(not is_sum and amount is not None),
                    "依赖完整": int(complete.get(identity, False))})
        rows.append(row)
        expected[calc.batch + ":" + identity] = {"核算分": amount, "价格金额已知": int(amount is not None)}
    calc._unified_price_expected = {TABLE: expected}
    return {TABLE: rows}


def expected_price_values(calc, result):
    if not hasattr(calc, "_unified_price_expected"):
        raise ValueError("price_inputs_must_be_built_before_verification")
    return deepcopy(calc._unified_price_expected)
