"""Tests for 5-mode order rules, foundation_19 parameter table, Feishu formula parity, and dual profits."""
from __future__ import annotations

from copy import deepcopy
import re

import pytest

from app.services import unified_finance_notes as notes
from app.services import unified_finance_store as store
from app.services.unified_finance_engine import calculate
from app.services.unified_finance_formulas import FormulaCalculation, MAIN_KNOWN_FLAGS
from app.services.unified_finance_formula_extensions import (
    KNOWN_FLAGS,
    build_extension_rows,
    expected_extension_values,
    install_extension_inputs,
    install_extensions,
)
from app.services.unified_finance_order_rules import (
    ORDER_CALC_TABLE,
    PARAM_TABLE,
    VALID_MODES,
)
from app.services.unified_finance_schema import SPECIAL
from app.services.unified_finance_source import build_snapshot


class MemoryFeishu:
    def __init__(self):
        self.state = {"tables": {key: {"table_id": key, "app_token": "APP1"} for key in SPECIAL}}
        self._fields = {key: {} for key in SPECIAL}
        for key, specs in SPECIAL.items():
            for spec in specs:
                self.ensure_field(key, spec)

    def fields(self, key):
        return deepcopy(self._fields[key])

    def ensure_field(self, key, spec):
        self._fields[key].setdefault(
            spec["field_name"],
            {**deepcopy(spec), "field_id": f"{key}__{spec['field_name']}"},
        )
        return self._fields[key][spec["field_name"]]

    def table_path(self, key):
        return key

    def request(self, method, path, *, json):
        key = path.split("/")[0]
        return {"field": self.ensure_field(key, json)}


def _split_args(arg_str: str) -> list[str]:
    out, depth, in_q, cur = [], 0, False, []
    for ch in arg_str:
        if ch == '"':
            in_q = not in_q
            cur.append(ch)
        elif not in_q and ch == "(":
            depth += 1
            cur.append(ch)
        elif not in_q and ch == ")":
            depth -= 1
            cur.append(ch)
        elif not in_q and depth == 0 and ch == ",":
            out.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)
    if cur:
        out.append("".join(cur).strip())
    return out


def eval_feishu_formula(
    expr: str,
    table_key: str,
    row: dict,
    all_rows: dict[str, list[dict]],
    formulas: dict[str, str],
) -> int | float | str | bool:
    """Independent evaluator for installed Feishu Bitable formula strings."""
    # Resolve a repeated FILTER dependency once per cell evaluation. Never
    # reuse across independent calls, since tests may edit settings in place.
    cache = {}
    def resolve(text, table, record, rows, rules):
        key = (text, table, id(record))
        if key not in cache:
            cache[key] = _eval_cell(text, table, record, rows, rules, resolve)
        return cache[key]
    return resolve(expr, table_key, row, all_rows, formulas)


def _eval_cell(expr, table_key, row, all_rows, formulas, resolve):
    import math

    expr = expr.strip()
    head_pat = re.compile(r"(SUM|COUNTA)\(bitable::\$table\[([^\]]+)\]\.FILTER\(")
    tail_pat = re.compile(r"\)\.\$field\[([^\]]+)\]\)" )
    while True:
        hm = head_pat.search(expr)
        if not hm:
            break
        func_name, src_tbl = hm.group(1), hm.group(2)
        cond_start = hm.end()
        depth, pos, in_q = 1, cond_start, False
        while pos < len(expr) and depth > 0:
            ch = expr[pos]
            if ch == '"':
                in_q = not in_q
            elif not in_q:
                if ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
            pos += 1
        assert depth == 0, f"Unbalanced FILTER parens in {expr}"
        cond_expr = expr[cond_start : pos - 1]
        tm = tail_pat.match(expr, pos - 1)
        assert tm is not None, f"Expected ).$field[...] at {expr[pos - 1 : pos + 30]}"
        target_fid = tm.group(1)
        m_start, m_end = hm.start(), tm.end()
        col_name = target_fid.split("__", 1)[1]
        matched_vals = []
        for cand in all_rows.get(src_tbl, []):
            def _repl_cur(cm):
                st, sc = cm.group(1).split("__", 1)
                fk = f"{st}:{sc}"
                if fk in formulas:
                    v = resolve(formulas[fk], st, cand, all_rows, formulas)
                else:
                    v = cand.get(sc)
                    if v is None:
                        v = 0 if (sc.endswith("分") or sc.endswith("已知") or sc.endswith("分摊")) else ""
                return repr(v)

            cond_sub = re.sub(r"CurrentValue\.\$field\[([^\]]+)\]", _repl_cur, cond_expr)
            if bool(resolve(cond_sub, table_key, row, all_rows, formulas)):
                f_key = f"{src_tbl}:{col_name}"
                val = (
                    resolve(formulas[f_key], src_tbl, cand, all_rows, formulas)
                    if f_key in formulas
                    else cand.get(col_name)
                )
                matched_vals.append(val)
        agg = (
            sum(int(v or 0) for v in matched_vals)
            if func_name == "SUM"
            else sum(1 for v in matched_vals if v not in (None, ""))
        )
        expr = expr[:m_start] + str(agg) + expr[m_end:]

    def repl_local(match):
        t_name, c_name = match.group(1).split("__", 1)
        assert t_name == table_key
        f_key = f"{t_name}:{c_name}"
        if f_key in formulas:
            val = resolve(formulas[f_key], t_name, row, all_rows, formulas)
        else:
            val = row.get(c_name)
            if val is None:
                val = "" if c_name in ("参数集", "系统识别模式", "人工指定模式", "订单编号", "月份", "分类") else 0
        return repr(val)

    py_expr = re.sub(r"bitable::\$table\[[^\]]+\]\.\$field\[([^\]]+)\]", repl_local, expr)
    # Replace standalone '=' outside string literals and outside >=, <=, != with '=='
    out_chars, in_q = [], False
    i = 0
    while i < len(py_expr):
        ch = py_expr[i]
        if ch in ('"', "'"):
            q = ch
            out_chars.append(ch)
            i += 1
            while i < len(py_expr) and py_expr[i] != q:
                if py_expr[i] == "\\" and i + 1 < len(py_expr):
                    out_chars.append(py_expr[i : i + 2])
                    i += 2
                else:
                    out_chars.append(py_expr[i])
                    i += 1
            if i < len(py_expr):
                out_chars.append(py_expr[i])
                i += 1
            continue
        if ch == "=" and (i == 0 or py_expr[i - 1] not in (">", "<", "!", "=")) and (i + 1 >= len(py_expr) or py_expr[i + 1] != "="):
            out_chars.append("==")
        elif ch == "&":
            out_chars.append("+")
        else:
            out_chars.append(ch)
        i += 1
    py_src = "".join(out_chars)
    env = {
        "__builtins__": {},
        "IF": lambda c, a, b: a if bool(c) else b,
        "AND": lambda *xs: all(bool(x) for x in xs),
        "OR": lambda *xs: any(bool(x) for x in xs),
        "NOT": lambda x: not bool(x),
        "MAX": max,
        "MIN": min,
        "ABS": abs,
        "INT": math.floor,
        "VALUE": float,
        "SUBSTITUTE": lambda value, before, after: str(value).replace(before, after),
        "ROUNDDOWN": lambda val, digits=0: int(val),
        "MOD": lambda a, b: a % b,
        "SUM": lambda *xs: sum(xs),
        "CONTAINTEXT": lambda text, sub: str(sub) in str(text),
    }
    return eval(py_src, env)


def _base_raw(orders, *, alipay_flows=None, sku_costs=None, factory_orders=None):
    return {
        "year": 2026,
        "as_of": "2026-12-05",
        "settings": [
            {"key": "fin_platform_commission_rate", "value": "0.05", "is_secret": False},
            {"key": "fin_tax_rate_estimate", "value": "0.02", "is_secret": False},
        ],
        "tables": {
            "orders": orders,
            "factory_orders": factory_orders or [],
            "pricing_sku_costs": sku_costs or [
                {
                    "id": 1,
                    "sku_code": "CAB-01",
                    "product_name": "中古餐边柜",
                    "spec": "1.6米",
                    "wood_cost": "2000",
                    "parts_cost": "400",
                    "packing_cost": "150",
                    "logistics_cost": "300",
                    "install_cost": "150",
                    "total_cost": "3000",
                }
            ],
            "alipay_flows": alipay_flows or [],
        },
    }


def _order(oid: str, **overrides):
    base = {
        "id": int(oid[-4:]) if oid[-4:].isdigit() else 1,
        "order_no": oid,
        "platform": "taobao",
        "shop_name": "畔色木作",
        "status": "completed",
        "order_date": "2026-07-10",
        "order_time": "2026-07-10T10:00:00+08:00",
        "pay_time": "2026-07-10T10:05:00+08:00",
        "product_name": "中古餐边柜",
        "sku": "1.6米",
        "sku_code": "CAB-01",
        "qty": 1,
        "paid_amount": "5000",
        "refund_amount": "0",
        "wood_cost_est": "2000",
        "est_parts": "400",
        "est_packing": "150",
        "est_logistics": "300",
        "est_install": "150",
        "theoretical_cost": "3000",
        "is_custom": False,
        "is_refill": False,
        "remark": "",
        "seller_memo": "",
        "buyer_message": "",
    }
    base.update(overrides)
    return base


def test_all_five_formula_modes_and_feishu_zero_cent_parity():
    orders = [
        # 1. 常规五分项 with settled factory wood bill replacing estimate (wood 2000 -> 1850 saves 150 yuan!)
        _order("202607101001", paid_amount="5000", actual_cost="1850"),
        # 2a. 样块固定套餐 (21 yuan -> 1 block * 6 + 2 + 5 = 13 yuan, NOT 85% of 21!)
        _order("202607101002", product_name="北美黑胡桃木样块", sku="样块", sku_code="", paid_amount="21", actual_packing="20"),
        # 2b. 插座固定套餐 (200 yuan pure socket -> 2 * 55 + 8 = 118 yuan, NOT 85% of 200!)
        _order("202607101003", paid_amount="200", remark="追加2个五孔插座"),
        # 3a. 片段比例85% (net_paid=400 <= 500 and < 3000, no wood bill -> 400*85% = 340 yuan)
        _order("202607101004", paid_amount="400", remark="微改尺寸补差价"),
        # 3b. 定制兜底85% (custom order 4000, est=3000 < 4000*85%=3400 -> 3400 yuan)
        _order("202607101005", paid_amount="4000", sku="尺寸定制", sku_code="CAB-01-改", is_custom=True),
        # 3c. 纯材料比例80%
        _order("202607101006", paid_amount="600", remark="纯增加材料费用，按80%核算"),
        # 4. 常规五分项 discounted order in [50%, 100%) > 500 yuan -> keeps full 3000 & warns!
        _order("202607101007", paid_amount="2000"),
        # 5a. 免商品本体 (addon transferred to main order 202607101001)
        _order("202607101008", paid_amount="300", remark="补差价成本归主订单 202607101001"),
        # 5b. 退货入库仅留实损 (full refund with 85 yuan incurred return logistics)
        _order("202607101009", paid_amount="5000", refund_amount="5000", actual_logistics="85", seller_memo="退货退款"),
    ]
    factory_orders = [
        {"id": 1, "platform_order_no": "202607101001", "qty": 1, "factory_bill_amount": "1850", "factory_cost_type": "normal"}
    ]
    flows = [
        # Remarked fulfillment payment -> foundation_25 (not deducted twice!)
        {"id": 1, "account": "企业号", "transaction_no": "TX-PACK", "transaction_time": "2026-07-15 12:00:00",
         "amount": "-1200.00", "counterparty": "和国(*和国)", "remark": "7月上半月打包结账", "reconciliation_type": "pending_review"},
        # Unremarked payment -> 待核杂费 (deducted in 最保守利润, added back in 常规核算利润!)
        {"id": 2, "account": "主力号", "transaction_no": "TX-UNREM", "transaction_time": "2026-07-16 12:00:00",
         "amount": "-250.00", "counterparty": "某商户", "remark": "收钱码收款", "reconciliation_type": "pending_review"},
    ]
    snap = build_snapshot(source=_base_raw(orders, alipay_flows=flows, factory_orders=factory_orders))
    result = calculate(snap)

    calc = FormulaCalculation(MemoryFeishu(), "b1")
    install_extension_inputs(calc)
    calc.install()
    install_extensions(calc)

    all_rows = {k: v["records"] for k, v in calc.write_inputs(result, write=False).items()}
    for k, ext_list in build_extension_rows(calc, result, snap).items():
        merged = {r["记录编号"]: r for r in all_rows.get(k, [])}
        for row in ext_list:
            merged.setdefault(row["记录编号"], {}).update(row)
        all_rows[k] = list(merged.values())

    expected = calc.expected_values(result)
    for tk, trows in expected_extension_values(calc, result).items():
        target = expected.setdefault(tk, {})
        for rid, fmap in trows.items():
            target.setdefault(rid, {}).update(fmap)

    assert len(all_rows[PARAM_TABLE]) == 1
    c02_by_id = {r["订单编号"]: r for r in all_rows[ORDER_CALC_TABLE]}

    # Evaluate live Feishu formula strings on every single order row in calculation_02
    wanted_modes_and_costs = {
        "202607101001": ("常规五分项", 285000, ""),          # 3000 - 2000 + 1850 = 2850.00 (实省实超!)
        "202607101002": ("样块固定套餐", 1300, ""),          # 6*1 + 2 + 5 = 13.00
        "202607101003": ("插座固定套餐", 11800, ""),         # 55*2 + 8 = 118.00
        "202607101004": ("片段比例85%", 34000, ""),         # 400 * 85% = 340.00
        "202607101005": ("定制兜底85%", 340000, ""),        # max(3000, 4000*85%=3400) = 3400.00
        "202607101006": ("纯材料比例80%", 48000, ""),       # 600 * 80% = 480.00
        "202607101007": ("常规五分项", 300000, "疑似打折亏损单待核"),
        "202607101008": ("免商品本体", 0, ""),
        "202607101009": ("退货入库仅留实损", 8500, ""),
    }
    for oid, (exp_mode, exp_cost_cents, exp_warn) in wanted_modes_and_costs.items():
        row = c02_by_id[oid]
        rec_id = f"b1:{oid}"
        got_mode = eval_feishu_formula(calc.formulas["calculation_02:生效计价模式"], "calculation_02", row, all_rows, calc.formulas)
        got_cost = eval_feishu_formula(calc.formulas["calculation_02:规则核算商品分"], "calculation_02", row, all_rows, calc.formulas)
        got_warn = eval_feishu_formula(calc.formulas["calculation_02:异常核查提示"], "calculation_02", row, all_rows, calc.formulas)
        assert got_mode == exp_mode, oid
        assert got_cost == exp_cost_cents == expected["calculation_02"][rec_id]["规则核算商品分"], oid
        assert got_warn == exp_warn, oid

    # Verify dual profit formulas on calculation_04 match Python 0-cent difference
    july_row = next(r for r in all_rows["calculation_04"] if r["月份"] == "2026-07")
    got_unrem = eval_feishu_formula(calc.formulas["calculation_04:未备注待核支出分"], "calculation_04", july_row, all_rows, calc.formulas)
    got_cons = eval_feishu_formula(calc.formulas["calculation_04:最保守利润分"], "calculation_04", july_row, all_rows, calc.formulas)
    got_align = eval_feishu_formula(calc.formulas["calculation_04:常规核算利润分"], "calculation_04", july_row, all_rows, calc.formulas)
    assert got_unrem == 25000  # Only the 250.00 unremarked flow; 1200.00 remarked packing went to foundation_25!
    assert got_align - got_cons == 25000
    assert got_unrem == expected["calculation_04"]["b1:2026-07"]["未备注待核支出分"]
    assert got_cons == expected["calculation_04"]["b1:2026-07"]["最保守利润分"]
    assert got_align == expected["calculation_04"]["b1:2026-07"]["常规核算利润分"]
    assert any(r["pending_cents"] == 120000 for r in result["datasets"]["pending_clearings"])


def test_manual_mode_override_pull_typo_guard_and_price_change_invalidation(finance_db_session):
    db = finance_db_session
    snap = build_snapshot(source=_base_raw([_order("202607102001", paid_amount="2000")]))
    res = calculate(snap)
    batch = store.stage(db, snap, res)
    db.commit()

    # 1. Valid Feishu manual override on calculation_02 ("片段比例85%")
    notes.save_note(
        db, batch_id=batch.id, table_key="calculation_02", row_id="202607102001",
        note="片段比例85%", expected_revision=0, author="feishu_user", origin="feishu",
    )
    updated_snap = notes.apply_notes(db, snap)
    updated_res = calculate(updated_snap)
    rule_row = updated_snap["normalized"]["order_rule_rows"][0]
    assert rule_row["effective_mode"] == "片段比例85%"
    assert rule_row["feishu_manual_mode"] == "片段比例85%"
    phys_comp = [c for c in updated_res["datasets"]["components"] if c["order_id"] == "202607102001" and c["category"] not in ("platform", "tax")]
    assert sum(c["cost_cents"] for c in phys_comp) == 170000  # 2000 * 85% = 1700.00

    # 2. Price change invalidates the manual override in BOTH Python and Feishu formula!
    changed_raw = _base_raw([_order("202607102001", paid_amount="2200")])
    changed_snap = build_snapshot(source=changed_raw)
    stale_snap = notes.apply_notes(db, changed_snap)
    stale_res = calculate(stale_snap)
    stale_rule = stale_snap["normalized"]["order_rule_rows"][0]
    assert stale_rule["allow_manual_mode"] == 0
    assert stale_snap["normalized"]["note_resolutions"][0]["state"] == "stale_source"

    calc = FormulaCalculation(MemoryFeishu(), "b2")
    install_extension_inputs(calc)
    calc.install()
    install_extensions(calc)
    all_rows = {k: v["records"] for k, v in calc.write_inputs(stale_res, write=False).items()}
    for k, ext_list in build_extension_rows(calc, stale_res, stale_snap).items():
        merged = {r["记录编号"]: r for r in all_rows.get(k, [])}
        for row in ext_list:
            merged.setdefault(row["记录编号"], {}).update(row)
        all_rows[k] = list(merged.values())
    c02_row = all_rows["calculation_02"][0]
    assert c02_row["人工指定模式"] == "片段比例85%"
    assert c02_row["允许人工模式"] == 0
    assert eval_feishu_formula(calc.formulas["calculation_02:生效计价模式"], "calculation_02", c02_row, all_rows, calc.formulas) == "常规五分项"
    assert eval_feishu_formula(calc.formulas["calculation_02:异常核查提示"], "calculation_02", c02_row, all_rows, calc.formulas) == "价格变动原指定模式待重审"

    # 3. Invalid mode typo falls back cleanly without breaking Feishu verification
    c02_row_typo = {**c02_row, "人工指定模式": "随便打八五折", "允许人工模式": 1}
    assert eval_feishu_formula(calc.formulas["calculation_02:生效计价模式"], "calculation_02", c02_row_typo, all_rows, calc.formulas) == "常规五分项"
    assert eval_feishu_formula(calc.formulas["calculation_02:异常核查提示"], "calculation_02", c02_row_typo, all_rows, calc.formulas) == "人工指定模式无效待核"


def test_verified_refunded_gross_not_duplicated_by_manual_physical():
    """verified_refunded_gross must only append once to manual_decisions per order."""
    from app.services.unified_finance_directory import foundation_rows
    from app.services.unified_finance_rolling import stable_identity

    raw = _base_raw([
        _order("202607109001", paid_amount="2766.94", refund_amount="2796.94", remark="重拍为主订单202607109002"),
        _order("202607109002", paid_amount="3000.00"),
    ])
    raw["tables"]["alipay_flows"] = [
        {"id": 1, "account": "企业号", "transaction_type": "交易付款", "reconciliation_type": "customer_payment",
         "amount": "2796.94", "platform_order_no": "202607109001", "transaction_no": "TX9001", "transaction_time": "2026-07-10 10:00:00"},
        {"id": 2, "account": "企业号", "transaction_type": "交易退款", "reconciliation_type": "refund",
         "amount": "-2796.94", "platform_order_no": "202607109001", "transaction_no": "TX9001", "transaction_time": "2026-07-10 12:00:00"},
    ]
    raw["tables"]["order_settlements"] = [
        {"id": 10, "order_no": "202607109001", "entry_type": "交易付款", "income": "2796.94", "expense": "0", "settle_time": "2026-07-10 10:00:00"},
    ]
    snap = build_snapshot(source=raw, as_of="2026-07-31")
    res = calculate(snap)
    decisions = [d for d in snap["normalized"]["manual_decisions"] if d.get("order_id") == "202607109001"]
    assert sum(1 for d in decisions if d.get("decision") == "verified_refunded_gross_overrides_legacy_paid") == 1
    f_rows = foundation_rows(snap, res, 1)
    for key in ("foundation_23", "control_05"):
        ids = [stable_identity(r) for r in f_rows[key]]
        assert len(ids) == len(set(ids))

