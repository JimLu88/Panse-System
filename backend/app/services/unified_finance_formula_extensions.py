"""Independent Feishu formulas for prepaid budgets and remaining cash.

Install inputs, install the main formulas, then install these formula columns.
Rows returned for calculation_01 are additions keyed by 记录编号: merge before
the first immutable write. All formula columns stay numeric; separate known
flags map an unknown result back to None during verification.
"""
from __future__ import annotations

from app.services.unified_finance_feishu import field
from app.services.unified_finance_schema import META


KNOWN_FLAGS = {
    'calculation_09': {'核算成本分':'金额已知','成本调整分':'调整已知'},
    "calculation_07": {"核算分": "价格金额已知"},
    "calculation_05": {"核对余额分": "余额已知", "快照可用分":"可用已知", "当前可用核算分": "当前可用已知"},
    "calculation_06": {"核算费用分": "费用已知","已入实账分":"入账明确","未覆盖预留分":"预留明确", "核算实付分": "实付已知",
                       "核算待付分": "待付已知", "核算待收分": "应收已知",
                       "核算待退分": "待退已知", "可用合计分": "可用合计已知",
                       "待收合计分": "待收合计已知", "待付合计分": "待付合计已知",
                       "待退合计分": "待退合计已知", "净后续流水分": "后续合计已知",
                       "剩余流水分": "现金预测已知"},
    "calculation_08": {"核算预算分": "预算已知", "核算发放分": "预算已知",
                       "核算退回分": "预算已知", "预算资产分": "预算已知",
                       "预算费用分": "预算已知", "未来现金分": "预算已知"},
}
from app.services import unified_finance_calculation_center as center
KNOWN_FLAGS.update(center.KNOWN_FLAGS)
from app.services import unified_finance_purchase_formulas as purchase_formulas
KNOWN_FLAGS.update(purchase_formulas.KNOWN_FLAGS)
from app.services import unified_finance_cost_tables as cost_tables
KNOWN_FLAGS.update(cost_tables.KNOWN_FLAGS)

from app.services.unified_finance_parameters import MONTH, month_ranges
KNOWN_FLAGS["calculation_15"] = {name:"齐全"+str(i) for i,name in enumerate(MONTH)}

from app.services.unified_finance_schema import SPECIAL
INPUT_FIELDS = {
    "calculation_19": SPECIAL["calculation_19"],
    "calculation_18": SPECIAL["calculation_18"],
    "calculation_16": SPECIAL["calculation_16"],
    "calculation_17": SPECIAL["calculation_17"],
    "calculation_15": [field(n,2) for n in ("起月","止月",*KNOWN_FLAGS["calculation_15"].values())],
    "calculation_14": [field("入账日"),field("业务日"),field("扣款分",2),field("返还分",2),
                       field("原件付款日",2),field("全资起始日",2),field("全资截止日",2)],
    "foundation_14": [field("预算编号"), field("事件类型"), field("事件金额分", 2)],
    "foundation_21": [field(name, 2) for name in ("净到账分", "实扣费用分", "到账已核", "扣费已核")],
    "calculation_01": [field("预算编号"), field("预算预留", 2), field("产品公式编号"), field("使用产品公式", 2)],
    "calculation_05": [field("截至日期"), field("账户性质")] + [field(name, 2) for name in
        ("余额分", "可用分", "余额已知", "可用已知", "同日真实现金", "当前可用已知")],
    "calculation_06": [field("类型")] + [field(name, 2) for name in
        ("入账明确","预留明确","预付已扣", "费用已知", "实付已知", "待付已知", "应收已知", "待退已知",
         "可用合计已知", "待收合计已知", "待付合计已知", "待退合计已知", "后续合计已知", "现金预测已知")],
    "calculation_08": [field("预算编号"), field("预算已知", 2)],
}


def install_extension_inputs(calc):
    if getattr(calc, "_extensions_inputs_ready", False):
        return
    for key, own_specs in INPUT_FIELDS.items():
        specs = {spec["field_name"]: spec for spec in META + own_specs}
        existing = calc.prepare_fields(key)
        for name, spec in specs.items():
            if name in existing and existing[name]["type"] != spec["type"]:
                raise ValueError("extension_field_type_changed:" + key + ":" + name)
        for spec in specs.values():
            if spec["field_name"] not in existing:
                # The exact metadata was just read under the caller's single
                # writer lock. After any unknown POST result a new invocation
                # rereads metadata, rather than replaying a field creation.
                calc.ensure_input_field(key, spec)
    # Main formula metadata also participates in these joins.
    for key in ("foundation_04", "foundation_06", "foundation_12"):
        calc.prepare_fields(key)
    from app.services.unified_finance_price_formulas import install_price_formulas
    install_price_formulas(calc)
    purchase_formulas.install(calc)
    center.install_inputs(calc)
    cost_tables.install_inputs(calc)
    from app.services.unified_finance_return_disposal import install_return_disposal_inputs
    install_return_disposal_inputs(calc)
    from app.services.unified_finance_order_rules import install_order_rule_inputs
    install_order_rule_inputs(calc)
    calc._extensions_inputs_ready = True


def _budget_sum(calc, destination, kind):
    return calc.filtered("foundation_14", "事件金额分", destination,
                         [("批次", "批次"), ("预算编号", "预算编号")],
                         extra=[f'{calc.ref("foundation_14", "事件类型", True)}="{kind}"'])


def budget_estimate_expression(calc):
    """Use in calculation_01 总依据分 when 预算预留=1, not Python remaining."""
    return (f'({_budget_sum(calc, "calculation_01", "fund")}'
            f'-{_budget_sum(calc, "calculation_01", "use")}'
            f'-{_budget_sum(calc, "calculation_01", "refund")})')


def install_extensions(calc):
    install_extension_inputs(calc)
    key = "calculation_05"
    # A bare field reference is a one-element array in Feishu. SUM makes the
    # formula an actual scalar integer instead of relying on client coercion.
    calc.formula(key, "快照可用分", f'SUM({calc.ref(key, "可用分")})')
    calc.formula(key, "核对余额分", f'SUM({calc.ref(key, "余额分")})')
    calc.formula(key, "当前可用核算分", f'IF({calc.ref(key, "同日真实现金")}=1,{calc.ref(key, "可用分")},0)')

    key = "calculation_08"
    funded = calc.formula(key, "核算预算分", _budget_sum(calc, key, "fund"))
    used = calc.formula(key, "核算发放分", _budget_sum(calc, key, "use"))
    refunded = calc.formula(key, "核算退回分", _budget_sum(calc, key, "refund"))
    calc.formula(key, "预算资产分", f"{funded}-{used}-{refunded}")
    calc.formula(key, "预算费用分", f"{funded}-{refunded}")
    calc.formula(key, "未来现金分", "0")

    key = "calculation_15"
    calc.formula("calculation_04","月份整数", f'VALUE(SUBSTITUTE({calc.ref("calculation_04","月份")},"-",""))')
    source = calc.ref("calculation_04","月份整数",True)
    filters = [f'{source}>={calc.ref(key,"起月")}', f'{source}<={calc.ref(key,"止月")}']
    for label in ("覆盖月数",*MONTH):
        count = label == "覆盖月数"
        expr = calc.filtered("calculation_04","记录编号" if count else label,key,
            [("批次","批次")],extra=filters,function="COUNTA" if count else "SUM")
        if not count:
            flag = calc.ref(key,KNOWN_FLAGS[key][label])
            expr = f'IF({flag}=1,{expr},"待核金额")'
        calc.formula(key,label,expr)
    for name in ("收入","成本","利润","房租","固定费用"):
        flag = calc.ref(key,KNOWN_FLAGS[key][name+"分"])
        calc.formula(key,name,f'IF({flag}=1,{calc.ref(key,name+"分")}/100,"待核金额")')
    key = "calculation_14"
    r = lambda n: calc.ref(key,n)
    calc.formula(key, "历史全资核对分",
                 f'IF(AND({r("原件付款日")}>0,{r("原件付款日")}>={r("全资起始日")},'
                 f'{r("原件付款日")}<={r("全资截止日")}),{r("扣款分")}-{r("返还分")},0)')
    calc.formula(key,"待清算分",f'IF({r("分类")}="订单代垫",{r("扣款分")}-{r("返还分")},0)')
    calc.formula(key,"商家实扣分",f'IF({r("分类")}="商家实扣",{r("扣款分")}-{r("返还分")},0)')
    calc.formula(key,"未归单返款分",f'IF({r("分类")}="平台返款待归单",{r("返还分")},0)')
    for name in ("待清算","商家实扣","未归单返款"):
        calc.formula(key,name,f'SUM({r(name+"分")})/100')
    key = "calculation_06"
    r = lambda name: calc.ref(key, name)
    kind = r("类型")
    matches = [("批次", "批次"), ("组件编号", "组件编号")]
    cost = calc.formula(key, "核算费用分", f'IF({kind}="应付",'
                        + calc.filtered("calculation_01", "核算分", key, matches) + ',0)')
    for label,field_name in (("已入实账分","实际分"),("未覆盖预留分","保守预留分")):
        calc.formula(key,label,f'IF({kind}="应付",'+calc.filtered("calculation_01",field_name,key,matches)+',0)')
    paid = calc.formula(key, "核算实付分", f'IF({kind}="应付",IF({r("预付已扣")}=1,{cost},'
                        + calc.filtered("foundation_12", "付款分", key, matches) + '),0)')
    calc.formula(key, "核算待付分", f'MAX(0,{cost}-{paid})')
    order_matches = [("批次", "批次"), ("订单编号", "订单编号")]
    gross = calc.filtered("foundation_04", "原收入分", key, order_matches)
    refund = calc.filtered("foundation_06", "退款分", key, order_matches)
    received = calc.filtered("foundation_21", "净到账分", key, order_matches)
    fees = calc.filtered("foundation_21", "实扣费用分", key, order_matches)
    advance = calc.filtered("calculation_14", "待清算分", key, order_matches)
    calc.formula(key, "核算待收分", f'IF({kind}="应收",MAX(0,{gross}-{refund}-{received}-{fees}-{advance}),0)')
    calc.formula(key, "核算待退分", f'IF({kind}="应收",MAX(0,{received}+{fees}+{advance}-({gross}-{refund})),0)')
    cash = calc.formula(key, "可用合计分", f'IF({kind}="现金预测",'
                        + calc.filtered("calculation_05", "当前可用核算分", key, [("批次", "批次")]) + ',0)')

    def summary(column, source_column, source_kind):
        return calc.formula(key, column, f'IF({kind}="现金预测",' + calc.filtered(
            key, source_column, key, [("批次", "批次")],
            extra=[f'{calc.ref(key, "类型", True)}="{source_kind}"']) + ',0)')

    due_in = summary("待收合计分", "核算待收分", "应收")
    due_out = summary("待付合计分", "核算待付分", "应付")
    refund_due = summary("待退合计分", "核算待退分", "应收")
    future = calc.formula(key, "净后续流水分", f"{due_in}-{due_out}-{refund_due}")
    calc.formula(key, "剩余流水分", f"{cash}+{future}")
    from app.services.unified_finance_bridge import install
    install(calc)
    center.install_formulas(calc)
    cost_tables.install_formulas(calc)
    from app.services.unified_finance_return_disposal import install_return_disposal_formulas
    install_return_disposal_formulas(calc)
    from app.services.unified_finance_order_rules import install_order_rule_formulas
    install_order_rule_formulas(calc)


def _base(calc, identity, **values):
    return {"记录编号": f"{calc.batch}:{identity}", "批次": str(calc.batch),
            "内容/订单": str(values.get("order_id") or values.get("month") or identity),
            "月份": str(values.get("month") or ""), "订单编号": str(values.get("order_id") or ""),
            "组件编号": str(values.get("component_id") or ""), "分类": str(values.get("category") or "")}


def _number(value):
    return value if type(value) is int else 0


def _known(value):
    return int(type(value) is int)


def build_extension_rows(calc, result, snapshot):
    inputs = result["formula_inputs"]
    rows = {key: [] for key in ("foundation_14", "foundation_21", "foundation_12", "calculation_01",
                                "calculation_05", "calculation_06", "calculation_08")}
    events = {event["id"]: event for event in inputs.get("cash_events", [])}
    for budget in inputs.get("budgets", []):
        identity = budget["id"]
        for field_name, kind, sign in (("fund_cash_event_ids", "fund", -1), ("refund_cash_event_ids", "refund", 1)):
            for event_id in budget.get(field_name, []):
                event = events.get(event_id, {})
                row = _base(calc, f"budget-event:{identity}:{kind}:{event_id}", **{k: budget.get(k) for k in ("month", "order_id", "category")})
                row.update(预算编号=identity, 事件类型=kind, 事件金额分=sign * _number(event.get("amount_cents")))
                rows["foundation_14"].append(row)
        for use in budget.get("uses", []):
            row = _base(calc, f"budget-event:{identity}:use:{use['id']}", month=use.get("month"), order_id=budget.get("order_id"))
            row.update(预算编号=identity, 事件类型="use", 事件金额分=_number(use.get("amount_cents")))
            rows["foundation_14"].append(row)
    for budget in result["datasets"].get("budgets", []):
        row = _base(calc, budget["id"], month=budget.get("month"))
        row.update(预算编号=budget["id"], 预算已知=int(all(budget.get(k) is not None for k in ("funded_cents", "used_cents", "refunded_cents"))))
        rows["calculation_08"].append(row)
    for span in result["formula_rows"]:
        row = {"记录编号": f"{calc.batch}:{span['id']}", "预算编号": str(span.get("budget_id") or ""),
               "预算预留": int(bool(span.get("budget_id") and "fund_cash_event_ids" in span)),
               "产品公式编号": (f"{calc.batch}:{span['price_formula_id']}" if span.get("price_formula_id") else ""),
               "使用产品公式": int(bool(span.get("price_formula_applies")))}
        rows["calculation_01"].append(row)
    for rec in inputs.get("receivables", []):
        row = _base(calc, rec["id"], order_id=rec.get("order_id"))
        row.update(净到账分=_number(rec.get("received_cents")), 实扣费用分=_number(rec.get("settlement_fee_cents")),
                   到账已核=_known(rec.get("received_cents")), 扣费已核=_known(rec.get("settlement_fee_cents")))
        rows["foundation_21"].append(row)
        for allocation in rec.get("settlement_allocations", []):
            row = _base(calc, allocation["id"], order_id=rec.get("order_id"), component_id=allocation.get("component_id"))
            row["付款分"] = _number(allocation.get("amount_cents"))
            rows["foundation_12"].append(row)
    for account in result["datasets"].get("accounts", []):
        row = _base(calc, account["id"])
        true_cash = (account["kind"] == "cash" and account.get("as_of") == result["as_of"])
        known = account["kind"] not in ("cash", "unknown") or (true_cash and account.get("available_cents") is not None)
        row.update(截至日期=account.get("as_of") or "", 账户性质=account.get("kind") or "unknown",
                   余额分=_number(account.get("balance_cents")), 可用分=_number(account.get("available_cents")),
                   余额已知=_known(account.get("balance_cents")), 可用已知=_known(account.get("available_cents")),
                   同日真实现金=int(true_cash), 当前可用已知=int(known))
        rows["calculation_05"].append(row)

    flags = tuple(set(flag for flag in KNOWN_FLAGS["calculation_06"].values()))
    for component in result["datasets"].get("components", []):
        row = {**_base(calc, "obligation:" + component["id"], component_id=component["id"],
                       month=component.get("month"), order_id=component.get("order_id"), category=component.get("category")),
               **{flag: 1 for flag in flags}, "类型": "应付", "预付已扣": int(bool(component.get("prepaid_budget")))}
        row.update(入账明确=_known(component.get("actual_cents")),预留明确=_known(component.get("reserve_cents")))
        row.update(费用已知=_known(component.get("cost_cents")), 实付已知=_known(component.get("paid_cents")),
                   待付已知=_known(component.get("outstanding_cents")))
        rows["calculation_06"].append(row)
    for rec in result["datasets"].get("receivables", []):
        row = {**_base(calc, "receivable:" + rec["id"], order_id=rec["order_id"], month=rec.get("month")),
               **{flag: 1 for flag in flags}, "类型": "应收", "预付已扣": 0}
        row.update(应收已知=_known(rec.get("receivable_cents")), 待退已知=_known(rec.get("refund_due_cents")))
        rows["calculation_06"].append(row)
    totals = result["totals"]
    row = {**_base(calc, "forecast-total"), **{flag: 1 for flag in flags}, "类型": "现金预测", "预付已扣": 0}
    for flag, key in (("可用合计已知", "available_cents"), ("待收合计已知", "receivable_cents"),
                      ("待付合计已知", "future_cash_reserve_cents"), ("待退合计已知", "refund_due_cents"),
                      ("后续合计已知", "net_future_cents"), ("现金预测已知", "remaining_cash_cents")):
        row[flag] = _known(totals.get(key))
    rows["calculation_06"].append(row)
    from app.services.unified_finance_price_formulas import build_price_rows
    rows["calculation_15"] = []
    months = result["datasets"].get("historical_months", result["datasets"].get("months",[]))
    for first,last,group in month_ranges(months):
        row = _base(calc, first+"~"+last, month=first+"~"+last)
        row.update(起月=int(first.replace("-","")),止月=int(last.replace("-","")))
        for name,flag in KNOWN_FLAGS["calculation_15"].items():
            row[flag] = int(all(type(m.get(MONTH[name])) is int for m in group))
        rows["calculation_15"].append(row)
    rows["calculation_14"] = [{**calc.base_row(item), "入账日":item.get("date") or "",
        **{name:int(item.get("history",{}).get(k,"0").replace("-",""))
           for name,k in [("原件付款日","payment_day"),("全资起始日","start"),("全资截止日","end")]},
        "业务日":item.get("business_date") or "", "扣款分":item["debit_cents"], "返还分":item["credit_cents"]}
        for item in result["datasets"].get("coupon_clearing",[])]
    rows.update(purchase_formulas.build_rows(calc, result))
    for key, price_rows in build_price_rows(calc, result, snapshot).items():
        rows.setdefault(key, []).extend(price_rows)
    from app.services.unified_finance_inventory import build_inventory_rows
    for key, inventory_rows in build_inventory_rows(calc, result, snapshot).items():
        rows.setdefault(key, []).extend(inventory_rows)
    for key, values in center.build_rows(calc, result, snapshot).items():
        # Merge additions before the adapter's immutable write, not a second row.
        existing = {r['记录编号']:r for r in rows.get(key, [])}
        for value in values:
            existing.setdefault(value['记录编号'], {}).update(value)
        rows[key] = list(existing.values())
    from app.services.unified_finance_return_disposal import build_return_disposal_rows
    for key, values in build_return_disposal_rows(calc, result, snapshot).items():
        existing = {r['记录编号']: r for r in rows.get(key, [])}
        for value in values:
            existing.setdefault(value['记录编号'], {}).update(value)
        rows[key] = list(existing.values())
    from app.services.unified_finance_order_rules import build_order_rule_rows
    for key, values in build_order_rule_rows(calc, result, snapshot).items():
        existing = {r['记录编号']:r for r in rows.get(key, [])}
        for value in values:
            existing.setdefault(value['记录编号'], {}).update(value)
        rows[key] = list(existing.values())
    from app.services.unified_finance_bridge import inputs
    rows.update(inputs(calc,result,snapshot))
    rows.update(cost_tables.build_rows(calc, result))
    return rows


def expected_extension_values(calc, result):
    expected = {key: {} for key in ("calculation_05", "calculation_06", "calculation_08")}
    for budget in result["datasets"].get("budgets", []):
        expected["calculation_08"][f"{calc.batch}:{budget['id']}"] = {
            "核算预算分": budget["funded_cents"], "核算发放分": budget["used_cents"],
            "核算退回分": budget["refunded_cents"], "预算资产分": budget["asset_cents"],
            "预算费用分": budget["cost_cents"], "未来现金分": budget["future_cash_reserve_cents"] if budget["funded_cents"] is not None else None}
    for account in result["datasets"].get("accounts", []):
        if account["kind"] in ("cash", "unknown"):
            available = account["available_cents"] if account.get("as_of") == result["as_of"] else None
        else:
            available = 0
        expected["calculation_05"][f"{calc.batch}:{account['id']}"] = {
            "核对余额分": account["balance_cents"],"快照可用分":account.get("available_cents"), "当前可用核算分": available}
    for component in result["datasets"].get("components", []):
        expected["calculation_06"][f"{calc.batch}:obligation:{component['id']}"] = {
            "核算费用分": component["cost_cents"],"已入实账分":component.get("actual_cents"),"未覆盖预留分":component.get("reserve_cents"), "核算实付分": component["paid_cents"],
            "核算待付分": component["outstanding_cents"], "核算待收分": 0, "核算待退分": 0}
    for rec in result["datasets"].get("receivables", []):
        expected["calculation_06"][f"{calc.batch}:receivable:{rec['id']}"] = {
            "核算费用分": 0, "核算实付分": 0, "核算待付分": 0,
            "核算待收分": rec["receivable_cents"], "核算待退分": rec["refund_due_cents"]}
    totals = result["totals"]
    expected["calculation_06"][f"{calc.batch}:forecast-total"] = {
        "可用合计分": totals.get("available_cents"), "待收合计分": totals.get("receivable_cents"),
        "待付合计分": totals.get("future_cash_reserve_cents"), "待退合计分": totals.get("refund_due_cents"),
        "净后续流水分": totals.get("net_future_cents"), "剩余流水分": totals.get("remaining_cash_cents")}
    from app.services.unified_finance_price_formulas import expected_price_values
    for key, values in expected_price_values(calc, result).items():
        expected.setdefault(key, {}).update(values)
    from app.services.unified_finance_inventory import expected_inventory_values
    from app.services.unified_finance_inventory_bridge import expected_inventory_actuals
    for mapping in (expected_inventory_values(calc,result),expected_inventory_actuals(calc)):
        for key, values in mapping.items():
            expected.setdefault(key,{}).update(values)
    expected.update(center.expected_values(calc,result))
    expected["calculation_15"] = {}
    months = result["datasets"].get("historical_months",result["datasets"].get("months",[]))
    for first,last,group in month_ranges(months):
        values = {"覆盖月数":len(group)}
        for label,k in MONTH.items():
            amounts = [r.get(k) for r in group]
            values[label] = sum(amounts) if all(type(v) is int for v in amounts) else None
        for name in ("收入","成本","利润","房租","固定费用"):
            values[name]=values[name+"分"]
        expected["calculation_15"][f"{calc.batch}:{first}~{last}"] = values
    expected["calculation_14"] = {f"{calc.batch}:{item['id']}":{
        "待清算分":item["coupon_clearing_cents"],"商家实扣分":item["merchant_cents"],
        "历史全资核对分":item["merchant_cents"] if item.get("history") else 0,
        "未归单返款分":item["platform_credit_cents"]} for item in result["datasets"].get("coupon_clearing",[])}
    for row in expected["calculation_14"].values():
        row.update({name:row[name+"分"] for name in ("待清算","商家实扣","未归单返款")})
    expected.update(purchase_formulas.expected_values(calc))
    from app.services.unified_finance_bridge import expected as bridge_expected
    expected.update(bridge_expected(calc,result))
    expected.update(cost_tables.expected_values(calc, result))
    from app.services.unified_finance_return_disposal import expected_return_disposal_values
    for key, values in expected_return_disposal_values(calc).items():
        target = expected.setdefault(key, {})
        for rec_id, fields_map in values.items():
            target.setdefault(rec_id, {}).update(fields_map)
    from app.services.unified_finance_order_rules import expected_order_rule_values
    for key, values in expected_order_rule_values(calc).items():
        target = expected.setdefault(key, {})
        for rec_id, fields_map in values.items():
            target.setdefault(rec_id, {}).update(fields_map)
    return expected
