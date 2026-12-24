"""Independent Feishu table (calculation_12: 退货实物处置台账) & parameter-driven formulas.

All full-refund produced furniture orders (and started-production custom full refunds)
enter this small dedicated disposal ledger (~8 rows/year) instead of hiding inside
1,000+ regular orders. Default state is conservative ("待处置压库中" -> 100% parameter loss,
or "已当现货原价重发" when ERP after_sales.second_inbound_confirmed == "已确认").
Staff update disposal outcomes via "你的备注" on calculation_12:
  1. 待处置压库中          — Sit in warehouse; charges 参数表[退货待处置计损百分数]% of body cost
  2. 已当现货原价重发 [单号] — Resold as spot stock; 0 body loss on returned order (1x cost on spot order)
  3. 已微瑕特价变现 <金额>   — Clearance/Xianyu sale; net body loss = MAX(0, 原本体成本 - 变现金额)
  4. 已报废或抵厂拆料 [抵扣] — Scrapped or factory material offset; net body loss = MAX(0, 原本体成本 - 抵扣额)
"""
from __future__ import annotations

from copy import deepcopy
import re
from typing import Any

from app.services.unified_finance_feishu import field
from app.services.unified_finance_pricing import money_cents

RETURN_DISPOSAL_TABLE = "calculation_12"
DISPOSAL_DATASET = "return_disposals"
PARAM_TABLE = "foundation_19"

DISPOSAL_STATUSES = (
    "待处置压库中",
    "已当现货原价重发",
    "已微瑕特价变现",
    "已报废或抵厂拆料",
)

DISPOSAL_TEXT_FIELDS = (
    "参数集",
    "商品与规格",
    "工厂单号",
    "退货来源状态",
    "系统默认状态",
    "解析处置状态",
    "关联接盘单号",
    "操作填写说明",
    "你的备注",
)

DISPOSAL_NUMERIC_FIELDS = (
    "原实付分",
    "有效退款分",
    "实账木作分",
    "本体暂估分",
    "已发生配件分",
    "已发生履约实损分",
    "解析回收抵扣分",
)

USAGE_GUIDE = (
    "在【你的备注】填：①现货重发(必填接收单号) ②特价变现 3200 ③报废(或抵厂拆料 500) ④待处置"
)

_ORDER_NO_RE = re.compile(r"(?<![A-Za-z0-9])(\d{12,30})(?![A-Za-z0-9])")
_AMOUNT_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9])(\d{1,7}(?:\.\d{1,2})?)\s*元?(?![A-Za-z0-9])")


def _half_up_pct(amount_cents: int, pct: int) -> int:
    num = abs(int(amount_cents) * int(pct))
    q, r = divmod(num, 100)
    ans = q + int(r * 2 >= 100)
    return ans if amount_cents >= 0 else -ans


def compute_disposal_loss_cents(
    status: str,
    body_cost_cents: int,
    recovery_cents: int,
    incurred_service_cents: int,
    pending_loss_pct: int = 100,
) -> tuple[int, int, int]:
    """Exact mirror of calculation_12 Feishu formulas: returns (net_body_loss, total_loss, saved_cents)."""
    body = max(0, int(body_cost_cents or 0))
    rec = max(0, int(recovery_cents or 0))
    srv = max(0, int(incurred_service_cents or 0))
    if status == "已当现货原价重发":
        net_body = 0
    elif status in ("已微瑕特价变现", "已报废或抵厂拆料"):
        net_body = max(0, body - rec)
    else:
        net_body = _half_up_pct(body, int(pending_loss_pct))
    total = net_body + srv
    saved = max(0, body - net_body)
    return net_body, total, saved


def _extract_recovery_amount_cents(text: str, excluded_order_nos: set[str]) -> int | None:
    cleaned = text
    for ono in excluded_order_nos:
        cleaned = cleaned.replace(ono, " ")
    # Strip dates like 2026-12-09 or 2026/12/09 so dates aren't misread as yuan amounts
    cleaned = re.sub(r"20\d{2}[-/.年]\d{1,2}(?:[-/.月]\d{1,2}日?)?", " ", cleaned)
    matches = _AMOUNT_TOKEN_RE.findall(cleaned)
    if not matches:
        return None
    try:
        val = money_cents(matches[0])
        return val if (val is not None and val >= 0) else None
    except ValueError:
        return None


def parse_disposal_note(
    note_text: str,
    *,
    default_status: str,
    body_cost_cents: int,
    has_wood_bill: bool,
    all_order_ids: set[str],
    self_order_id: str,
) -> dict[str, Any]:
    """Parse human note on calculation_12 into deterministic disposal operands."""
    raw = (note_text or "").strip()
    if not raw:
        return {
            "valid": True,
            "status": default_status,
            "recovery_cents": 0,
            "target_order_id": "",
            "reason": f"未填写人工处置备注，按系统默认状态「{default_status}」核算。",
        }
    if any(w in raw for w in ("不确定", "可能", "？", "?")):
        return {
            "valid": False,
            "status": default_status,
            "recovery_cents": 0,
            "target_order_id": "",
            "reason": "备注含不确定表述，保持默认压库保守计损；确认后请写明确处置状态。",
        }

    found_orders = [m for m in _ORDER_NO_RE.findall(raw) if m != self_order_id]
    target_oid = next((m for m in found_orders if m in all_order_ids), "")

    def reject(reason):
        return dict(valid=False, status=default_status, recovery_cents=0, target_order_id="", reason=reason)

    if re.search(r"未(?!生产|制作)|不曾|尚未|没有|没卖|未变现|不卖|预计|估计|计划|准备|拟|将要|别|不要|取消重发|暂时|暂不|待确认|待售|无需|并非|不是",raw):
        return reject("备注含未发生、否定或预计，不能作为实际回收依据。")
    directives = [any(k in raw for k in keys) for keys in (
        ("现货重发", "原价重发", "现货已售", "现货卖出", "二次销售"),
        ("变现", "折价处理", "闲鱼"), ("抵厂","拆料","报废","毁损","抵扣工厂"),
        ("未生产","未制作","取消制作"), ("待处置","压库","在库"))]
    if sum(directives) != 1:
        return reject("请选择一个明确处置状态。入库不能代替销售凭证。")
    if directives[0] and (not target_oid or len(found_orders) != 1 or self_order_id in raw):
        return reject("重售须有唯一、有效且不同的接收订单。")
    if directives[1] and not re.fullmatch(r"(已微瑕特价变现|特价变现|打折变现|变现|闲鱼|折价处理)\s*[：:]?\s*[0-9]{1,7}(?:[.][0-9]{1,2})?\s*元?",raw):
        return reject("请填写唯一实际回收金额。")

    # 1. 已当现货原价重发
    if directives[0]:
        if found_orders and not target_oid:
            return {
                "valid": False,
                "status": default_status,
                "recovery_cents": 0,
                "target_order_id": "",
                "reason": f"填写的接盘订单号 {found_orders[0]} 不在本账期有效订单中，暂保持原状态待核。",
            }
        suffix = f"（关联接盘单 {target_oid}）" if target_oid else ""
        return {
            "valid": True,
            "status": "已当现货原价重发",
            "recovery_cents": 0,
            "target_order_id": target_oid,
            "reason": f"人工确认退货实物已当现货重发{suffix}：本退单免商品本体重复成本，仅留履约实损。",
        }

    # 2. 已微瑕特价变现
    if any(k in raw for k in ("已微瑕特价变现", "微瑕", "特价变现", "打折变现", "闲鱼", "折价处理", "变现")):
        amt = _extract_recovery_amount_cents(raw, set(found_orders) | {self_order_id})
        if amt is None:
            return {
                "valid": False,
                "status": default_status,
                "recovery_cents": 0,
                "target_order_id": "",
                "reason": "特价/闲鱼变现需同时写明收回金额（例如：特价变现 3200），暂保持原状态。",
            }
        capped = min(max(0, int(body_cost_cents)), amt)
        return {
            "valid": True,
            "status": "已微瑕特价变现",
            "recovery_cents": capped,
            "target_order_id": "",
            "reason": f"人工确认微瑕/特价变现收回 {capped / 100:.2f} 元，差额计入本退单商品净损。",
        }

    # 3. 未生产取消 (only allowed when no actual factory bill exists!)
    if any(k in raw for k in ("未生产", "未制作", "取消制作")):
        if has_wood_bill:
            return {
                "valid": False,
                "status": default_status,
                "recovery_cents": 0,
                "target_order_id": "",
                "reason": "该退单已有核实工厂结账单，不能按未生产清零；若工厂同意抵扣请填「抵厂拆料 金额」。",
            }
        return {
            "valid": True,
            "status": "已报废或抵厂拆料",
            "recovery_cents": max(0, int(body_cost_cents)),
            "target_order_id": "",
            "reason": "人工核实该定制全退单未实际生产且无工厂账单，冲回整单预估成本。",
        }

    # 4. 已报废或抵厂拆料
    if any(k in raw for k in ("已报废或抵厂拆料", "报废", "抵厂", "拆料", "抵扣工厂", "毁损")):
        amt = _extract_recovery_amount_cents(raw, set(found_orders) | {self_order_id}) or 0
        capped = min(max(0, int(body_cost_cents)), amt)
        return {
            "valid": True,
            "status": "已报废或抵厂拆料",
            "recovery_cents": capped,
            "target_order_id": "",
            "reason": f"人工确认报废/抵厂拆料（抵扣回收 {capped / 100:.2f} 元），净损计入本退单。",
        }

    # 5. 待处置压库中
    if any(k in raw for k in ("待处置压库中", "待处置", "压库", "未售", "在库")):
        return {
            "valid": True,
            "status": "待处置压库中",
            "recovery_cents": 0,
            "target_order_id": "",
            "reason": "人工确认退货仍在库待处置，按参数表待处置比例保守计损。",
        }

    return {
        "valid": False,
        "status": default_status,
        "recovery_cents": 0,
        "target_order_id": "",
        "reason": f"未识别的处置状态「{raw}」，请填：现货重发 / 特价变现 金额 / 报废(或抵厂 金额) / 待处置。",
    }


def apply_return_disposal_override(
    normalized: dict[str, Any],
    order_id: str,
    note_text: str,
    *,
    origin: str,
    note_id: int | None = None,
) -> tuple[bool, int, str]:
    """Apply a human note on calculation_12 to return_disposals, components, allocations, and order_rule_rows."""
    from app.services.unified_finance_order_rules import load_rule_parameters

    disposals = normalized.get(DISPOSAL_DATASET, [])
    rec = next((r for r in disposals if str(r.get("id")) == str(order_id)), None)
    order_fact = next((o for o in normalized.get("orders", []) if str(o.get("id")) == str(order_id)), None)
    rule_info = next((r for r in normalized.get("order_rule_rows", []) if str(r.get("order_id")) == str(order_id)), None)
    if not rec or not order_fact:
        return False, 0, "未在退货实物处置台账中找到对应订单。"

    all_oids = {str(o.get("id")) for o in normalized.get("orders", [])}
    body_cost = int(rec.get("basis_estimate_cents",rec.get("wood_actual_cents")) or 0) + int(rec.get("parts_incurred_cents") or 0)
    parsed = parse_disposal_note(
        note_text,
        default_status=str(rec.get("default_status") or "待处置压库中"),
        body_cost_cents=body_cost,
        has_wood_bill=bool(rec.get("has_wood_bill")),
        all_order_ids=all_oids,
        self_order_id=str(order_id),
    )
    rec["human_note"] = (note_text or "").strip()
    if not parsed["valid"]:
        return False, 0, parsed["reason"]
    if rec.get("parts_incurred_cents") and any(k in str(note_text) for k in ("未生产", "未制作", "取消制作")):
        return False, 0, "存在配件实账，先核实配件是否回收或抵扣，不能按未生产直接清零。"

    params = normalized.get("order_rule_parameters") or load_rule_parameters()
    pending_pct = int(params.get("退货待处置计损百分数", 100))
    old_total = int(rec.get("total_loss_cents") or 0)
    incurred_srv = int(rec.get("service_incurred_cents") or 0)
    net_body, new_total, saved_cents = compute_disposal_loss_cents(
        parsed["status"], body_cost, parsed["recovery_cents"], incurred_srv, pending_pct
    )

    # A note is a proposal. It must never create actuals or release an existing allocation.
    if parsed["target_order_id"]:
        target = next((o for o in normalized["orders"] if o["id"] == parsed["target_order_id"]), None)
        if (not target or target.get("status") in {"cancelled", "closed","pending_payment"} or
                not target.get("gross_cents") or any(x.get("target_order_id") == target["id"]
                and x is not rec for x in disposals)):
            return False, 0, "接收订单无效或已占用。"
        if not any(x.get("returned_order_id")==order_id and x.get("sale_order_id")==target["id"]
                   and x.get("inventory_event_id") and x.get("verified") is True
                   for x in normalized.get("return_sale_evidence", [])):
            return False, 0, "尚无对应退货实物的二次出库证明，保留原损失。"
    if new_total == old_total and parsed["status"] == rec["effective_status"]:
        return True, 0, "保持现有退货处置和凭据。"
    if new_total < old_total and not parsed["target_order_id"] and not any(
            x.get("order_id")==order_id and x.get("amount_cents")==old_total-new_total
            and x.get("source_id") and x.get("verified") is True for x in normalized.get("recovery_evidence", [])):
        return False, 0, "需要核对回收、取消或抵扣凭据，保留原损失。"
    physical = {c["id"] for c in normalized.get("components", []) if c.get("order_id")==order_id
                and c.get("category") not in {"platform","tax","aftersales"}}
    if any(a["component_id"] in physical for a in normalized.get("allocations", [])):
        return False, 0, "已有核销凭据，禁止备注释放已核销金额。"
    rec.update(
        effective_status=parsed["status"],
        recovery_cents=parsed["recovery_cents"],
        target_order_id=parsed["target_order_id"],
        net_body_loss_cents=net_body,
        total_loss_cents=new_total,
        saved_cents=saved_cents,
        treatment=parsed["reason"],
    )

    # Rebuild physical components on the returned order to match calculation_12 exact formula total
    phys_cats = {"platform", "tax", "aftersales"}
    old_phys = [
        c for c in normalized.get("components", [])
        if str(c.get("order_id")) == str(order_id) and c.get("category") not in phys_cats
    ]
    old_comp_ids = {c["id"] for c in old_phys}
    normalized["components"] = [
        c for c in normalized.get("components", [])
        if c["id"] not in old_comp_ids
    ]

    wood_raw = int(rec.get("basis_estimate_cents",rec.get("wood_actual_cents")) or 0)
    parts_raw = int(rec.get("parts_incurred_cents") or 0)
    new_wood = min(wood_raw, net_body)
    new_parts = max(0, net_body - new_wood) if parts_raw > 0 else 0
    if new_wood + new_parts < net_body:
        new_wood = net_body

    ev_base = {"source": "return_disposal_ledger", "status": parsed["status"], "note_id": note_id, "origin": origin}
    if new_wood > 0:
        cid = f"order:{order_id}:wood"
        normalized["components"].append({
            "id": cid, "order_id": str(order_id), "month": order_fact["month"], "category": "wood",
            "quantity": 1, "estimate_cents": new_wood, "conservative_cents": None,
            "actuals": [{"id": f"{cid}:actual", "start": 0, "quantity": 1, "amount_cents": new_wood,
                         "final": True, "evidence": ev_base}],
            "source_basis": ev_base,
        })
        if "basis_estimate_cents" in rec:
            normalized["components"][-1]["actuals"]=[]
            normalized["components"][-1]["conservative_cents"]=new_wood
    if new_parts > 0:
        cid = f"order:{order_id}:parts"
        normalized["components"].append({
            "id": cid, "order_id": str(order_id), "month": order_fact["month"], "category": "parts",
            "quantity": 1, "estimate_cents": new_parts, "conservative_cents": None,
            "actuals": [{"id": f"{cid}:actual", "start": 0, "quantity": 1, "amount_cents": new_parts,
                         "final": True, "evidence": ev_base}],
            "source_basis": ev_base,
        })
    srv_breakdown = rec.get("service_breakdown_cents") or {}
    for cat in ("packing", "logistics", "install"):
        sv = int(srv_breakdown.get(cat) or 0)
        if sv > 0:
            cid = f"order:{order_id}:{cat}"
            normalized["components"].append({
                "id": cid, "order_id": str(order_id), "month": order_fact["month"], "category": cat,
                "quantity": 1, "estimate_cents": sv, "conservative_cents": None,
                "actuals": [{"id": f"{cid}:actual", "start": 0, "quantity": 1, "amount_cents": sv,
                             "final": True, "evidence": ev_base}],
                "source_basis": ev_base,
            })

    # Rebalance any payment allocations pointing to reduced/removed physical components
    new_limits = {
        c["id"]: sum(int(a["amount_cents"]) for a in c.get("actuals", []))
        for c in normalized["components"]
        if str(c.get("order_id")) == str(order_id) and c.get("category") not in phys_cats
    }
    kept_allocs = []
    released_by_payment: dict[str, int] = {}
    for alloc in normalized.get("allocations", []):
        cid = alloc.get("component_id")
        if cid not in old_comp_ids:
            kept_allocs.append(alloc)
            continue
        cap = new_limits.get(cid, 0)
        amt = int(alloc.get("amount_cents") or 0)
        if amt <= cap and cap > 0:
            kept_allocs.append(alloc)
            new_limits[cid] = cap - amt
        else:
            keep = max(0, cap)
            if keep > 0:
                kept_allocs.append({**alloc, "amount_cents": keep})
                new_limits[cid] = 0
            diff = amt - keep
            if diff > 0:
                pid = str(alloc.get("payment_id") or "")
                released_by_payment[pid] = released_by_payment.get(pid, 0) + diff
    normalized["allocations"] = kept_allocs

    if released_by_payment:
        active_pids = {a.get("payment_id") for a in kept_allocs}
        cash_by_id = {e["id"]: e for e in normalized.get("cash_events", [])}
        kept_payments = []
        for pay in normalized.get("payments", []):
            pid = pay["id"]
            rel = released_by_payment.get(pid, 0)
            if rel > 0:
                ce = cash_by_id.get(pay.get("cash_event_id"))
                if ce:
                    normalized.setdefault("period_expense_candidates", []).append({
                        "id": f"return-disposal-clearing:{order_id}:{pid}",
                        "month": ce["date"][:7],
                        "category": "退货实物处置成本冲回核销",
                        "amount_cents": rel,
                        "cash_event_id": ce["id"],
                        "source_id": ce["source_id"],
                        "deduplication_confirmed": True,
                        "treatment": f"原退单 {order_id} 实物处置({parsed['status']})释放重复本体成本，原厂账付款保留核销不重计费用",
                    })
            if pid in active_pids:
                kept_payments.append(pay)
        normalized["payments"] = kept_payments

    # Synchronize calculation_02 rule row so calculation_02 & calculation_12 match to the exact fen
    if rule_info is not None:
        ops = dict(rule_info.get("operands") or {})
        for cn in ("木作", "配件", "打包", "物流", "安装"):
            ops[f"实账{cn}分"] = 0
            ops[f"有{cn}实账"] = 0
        if new_wood > 0:
            ops["实账木作分"] = new_wood
            ops["有木作实账"] = 1
        if new_parts > 0:
            ops["实账配件分"] = new_parts
            ops["有配件实账"] = 1
        for eng, cn in (("packing", "打包"), ("logistics", "物流"), ("install", "安装")):
            sv = int(srv_breakdown.get(eng) or 0)
            if sv > 0:
                ops[f"实账{cn}分"] = sv
                ops[f"有{cn}实账"] = 1
        new_mode = "退货入库仅留实损" if net_body == 0 else "纯实账直取"
        if new_total == 0:
            new_mode = "免商品本体"
        ops["五分项预估齐全"] = 1
        ops["原整单预估分"] = 0
        if "basis_estimate_cents" in rec and new_wood>0:
            ops.update({"实账木作分":-1,"有木作实账":0,"五分项预估齐全":0,"原整单预估分":new_total})
            new_mode="常规五分项"
        rule_info["operands"] = ops
        rule_info["system_mode"] = new_mode
        if not rule_info.get("feishu_manual_mode"):
            rule_info["effective_mode"] = new_mode
        rule_info["reason"] = f"退货处置台账({parsed['status']})：{parsed['reason']}"

    return True, new_total - old_total, parsed["reason"]


def attach(result: dict[str, Any], snapshot: dict[str, Any]) -> None:
    norm = snapshot.get("normalized") if isinstance(snapshot, dict) else {}
    norm = norm if isinstance(norm, dict) else {}
    rows = [deepcopy(r) for r in norm.get(DISPOSAL_DATASET, []) if isinstance(r, dict) and r.get("id")]
    result.setdefault("datasets", {})[DISPOSAL_DATASET] = sorted(rows, key=lambda r: (str(r.get("month") or ""), str(r["id"])))


def install_return_disposal_inputs(calc) -> None:
    existing = calc.prepare_fields(RETURN_DISPOSAL_TABLE)
    specs = (
        [field(n) for n in DISPOSAL_TEXT_FIELDS]
        + [field(n, 2, formatter="0") for n in DISPOSAL_NUMERIC_FIELDS]
    )
    for spec in specs:
        if spec["field_name"] not in existing:
            calc.ensure_input_field(RETURN_DISPOSAL_TABLE, spec)


def install_return_disposal_formulas(calc) -> None:
    """Install 100% transparent Option-2 disposal formulas on calculation_12."""
    install_return_disposal_inputs(calc)
    key = RETURN_DISPOSAL_TABLE
    r = lambda name: calc.ref(key, name)
    p_matches = [("批次", "批次"), ("参数集", "参数集")]
    pending_pct = calc.filtered(PARAM_TABLE, "退货待处置计损百分数", key, p_matches)

    body_orig = calc.formula(
        key,
        "商品本体原实账分",
        f'({r("实账木作分")}+{r("本体暂估分")}+{r("已发生配件分")})',
    )
    status_ref = r("解析处置状态")
    pending_loss_expr = f'INT(({body_orig}*{pending_pct}+50)/100)'
    recovery_loss_expr = f'MAX(0,{body_orig}-{r("解析回收抵扣分")})'
    net_body = calc.formula(
        key,
        "应计商品本体净损分",
        f'IF({status_ref}="已当现货原价重发",0,'
        f'IF(OR({status_ref}="已微瑕特价变现",{status_ref}="已报废或抵厂拆料"),'
        f'{recovery_loss_expr},{pending_loss_expr}))',
    )
    calc.formula(
        key,
        "本单退货总计损分",
        f'({net_body}+{r("已发生履约实损分")})',
    )
    calc.formula(
        key,
        "处置节省冲回分",
        f'MAX(0,{body_orig}-{net_body})',
    )


def build_return_disposal_rows(calc, result: dict[str, Any], snapshot: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    from app.services.unified_finance_order_rules import load_rule_parameters

    norm = snapshot.get("normalized") if isinstance(snapshot, dict) else {}
    norm = norm if isinstance(norm, dict) else {}
    params = dict(norm.get("order_rule_parameters") or load_rule_parameters())
    pending_pct = int(params.get("退货待处置计损百分数", 100))

    items = result.get("datasets", {}).get(DISPOSAL_DATASET, [])
    out_rows = []
    expected = {}
    for item in items:
        oid = str(item["id"])
        rec_id = f"{calc.batch}:{DISPOSAL_DATASET}:{oid}"
        wood_c = int(item.get("basis_estimate_cents",item.get("wood_actual_cents")) or 0)
        parts_c = int(item.get("parts_incurred_cents") or 0)
        srv_c = int(item.get("service_incurred_cents") or 0)
        rec_c = int(item.get("recovery_cents") or 0)
        eff_status = str(item.get("effective_status") or "待处置压库中")
        body_orig = wood_c + parts_c
        net_body, total_loss, saved_c = compute_disposal_loss_cents(
            eff_status, body_orig, rec_c, srv_c, pending_pct
        )
        row = {
            "记录编号": rec_id,
            "批次": str(calc.batch),
            "内容/订单": oid,
            "月份": str(item.get("month") or ""),
            "订单编号": oid,
            "组件编号": f"return:{oid}",
            "分类": "生产待核，仅预留" if "basis_estimate_cents" in item else "已产退货实物处置",
            "参数集": "default",
            "商品与规格": str(item.get("product_label") or "")[:120],
            "工厂单号": str(item.get("factory_nos") or ""),
            "退货来源状态": str(item.get("source_return_state") or ""),
            "系统默认状态": str(item.get("default_status") or "待处置压库中"),
            "解析处置状态": eff_status,
            "关联接盘单号": str(item.get("target_order_id") or ""),
            "操作填写说明": USAGE_GUIDE,
            "你的备注": "",
            "详情": (
                f"已采纳备注「{item.get('human_note')}」｜{item.get('treatment') or ''}"
                if item.get("human_note")
                else str(item.get("treatment") or "")
            ),
            "原实付分": int(item.get("gross_cents") or 0),
            "有效退款分": int(item.get("refund_cents") or 0),
            "实账木作分": wood_c if item.get("has_wood_bill") else 0,
            "本体暂估分": 0 if item.get("has_wood_bill") else wood_c,
            "已发生配件分": parts_c,
            "已发生履约实损分": srv_c,
            "解析回收抵扣分": rec_c,
        }
        out_rows.append(row)
        expected[rec_id] = {
            "商品本体原实账分": body_orig,
            "应计商品本体净损分": net_body,
            "本单退货总计损分": total_loss,
            "处置节省冲回分": saved_c,
        }

    calc._unified_return_disposal_expected = {RETURN_DISPOSAL_TABLE: expected}
    return {RETURN_DISPOSAL_TABLE: out_rows}


def expected_return_disposal_values(calc) -> dict[str, dict[str, dict[str, Any]]]:
    return deepcopy(getattr(calc, "_unified_return_disposal_expected", {}))
