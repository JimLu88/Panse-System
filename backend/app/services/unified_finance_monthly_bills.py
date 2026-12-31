"""Proportional order-month allocation for monthly/multi-month accessory supplier bills.

Rules enforced:
1. Order-month scoping: covered orders are selected strictly by ``order_date`` month
   (``order['month']``), matching how P&L attributes order revenue and costs.
2. Split bills at calendar-year boundaries within the configured financial history.
   Only months before the history start clear as prior-period payments. Keep the
   future portion unallocated and never spend the same payment twice.
3. Proportional subcomponent replacement: each year's bill share is split across all
   eligible covered orders in exact proportion to each order's unsettled original
   subcomponent estimate (largest-remainder integer-cent conservation via
   ``allocation_operands``), feeding ``calculation_11 -> foundation_13 -> calculation_01 -> calculation_02``
   without erasing other unsettled accessory subcomponents on the same order.
"""
from __future__ import annotations

from collections import defaultdict
from copy import deepcopy
import re
from typing import Any

from app.services.unified_finance_order_rules import half_up_cents
from app.services.unified_finance_pricing import money_cents, positive_quantity
from app.services.unified_finance_purchase_evidence import allocation_operands

# Disjoint pricing_sku_costs field groups for proportional order allocation
SUBCOMPONENT_PRICING_FIELDS: dict[str, tuple[str, ...]] = {
    "glass": ("glass",),
    "electric_rail": ("electric_rail",),
    "rock_slab": ("rock_slab",),
    "hardware": (
        "drawer_rail",
        "led_strip",
        "iron_pin",
        "connector",
        "plastic_rail",
        "mini_handle",
        "embedded_sleeve",
        "cable_mgmt",
    ),
    # Combined rail + LED + small hardware bill (e.g. 12-2月轨道灯带配件采购)
    "rail_led": (
        "electric_rail",
        "drawer_rail",
        "led_strip",
        "aluminum_rail",
        "plastic_rail",
        "iron_pin",
        "connector",
        "embedded_sleeve",
    ),
}


def expand_months(start_month: str, end_month: str) -> list[str]:
    if not re.fullmatch(r"20\d{2}-(0[1-9]|1[0-2])", str(start_month or "")):
        return []
    if not re.fullmatch(r"20\d{2}-(0[1-9]|1[0-2])", str(end_month or "")):
        return []
    if start_month > end_month:
        return []
    y, m = map(int, start_month.split("-"))
    out: list[str] = []
    while f"{y:04d}-{m:02d}" <= end_month:
        out.append(f"{y:04d}-{m:02d}")
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


def retained_sku(order, details):
    """A cancelled line may still be the ERP header SKU; never change the source."""
    imported = [r for r in details if r.get("source") == "import" and not r.get("bom_material_code")
                and (r.get("sku_code") or r.get("sub_order_no") != order.get("order_no"))]
    removed = [r for r in imported if r.get("line_status") in {"cancelled","closed"}
               or r.get("refund_status") == "退款成功"]
    if not order.get("sku_code") or not any(r.get("sku_code") == order["sku_code"] for r in removed):
        return order
    kept = [r for r in imported if r not in removed]
    if not kept:
        return order
    ids = [x.get("sub_order_no") for x in imported]
    header_refund = money_cents(order.get("refund_amount"))
    if (len(kept) != 1 or header_refund is None or header_refund < 0
            or (header_refund and header_refund != sum(money_cents(r.get("refund_amount")) or 0 for r in removed)) or not all(ids) or len(set(ids)) != len(ids)
            or kept[0].get("line_status") not in {"paid","signed","shipped","completed","finished"}
            or not kept[0].get("sku_code") or not positive_quantity(kept[0].get("qty"))
            or not all(r.get("refund_status") == "退款成功" and (money_cents(r.get("amount")) or 0)>0
                       and money_cents(r.get("amount")) == money_cents(r.get("refund_amount")) for r in removed)
            or (money_cents(kept[0].get("amount")) or 0) <= 0
            or money_cents(kept[0].get("amount")) != (money_cents(order.get("paid_amount")) or 0) - (money_cents(order.get("refund_amount")) or 0)):
        return {**order, "uncertain_sku": True}
    line = kept[0]
    return {**order, "sku_code":line["sku_code"], "sku":line.get("sku_name"),
            "product_name":line.get("product_name"), "qty":line["qty"], "retained_suborder":line["sub_order_no"]}


def _materials(text, rules):
    has = lambda k: any(word in text for word in rules["月结·"+k])
    rail = has("轨道") and has("灯带")
    flags = {"glass":has("玻璃"), "rock_slab":has("岩板"),
             "hardware":has("五金"), "electric_rail":has("电力轨道") and not rail, "rail_led":rail}
    hits = {k for k,v in flags.items() if v}
    if hits.intersection({"rock_slab","glass"}) and (has("灯带") or has("轨道")):
        hits.add("mixed")
    return hits


def _label(norm, text, day, key):
    match = re.match(r"(20\d{2})-(0[1-9]|1[0-2])", str(day or ""))
    from app.services.unified_finance_parameters import bill_rules
    rules = bill_rules(norm.get("master_controls"))
    if len(_materials(text,rules))>1 and ("月" in text or "年" in text):
        norm.setdefault("gaps", []).append({"id":"mixed_bill:"+key, "code":"mixed_bill",
            "message":"同票含多种配件，保留逐单预估，待拆分票额", "action":"按供应商明细拆分，不按第一项全额核销",
            "blocking":True,"month":day[:7] if match else None})
        return None
    if not match and not re.search(r"20\d{2}年",text):
        return None
    parsed = parse_explicit_monthly_bill_label(text, rules=rules, reference_year=int(match[1]) if match else 0)
    if parsed and match and not re.search(r"20\d{2}年", text):
        start,end,kind = parsed
        if start[:4] != end[:4] and match[2] >= start[5:]:
            return match[1]+start[4:], str(int(match[1])+1)+end[4:], kind
        if start[:4] == end[:4] and start[5:] > match[2]:
            # No guess between last year's bill and an advance.
            norm.setdefault("gaps", []).append({"id":"bill_year:"+key, "code":"bill_year",
                "message":"未写年份且账期晚于付款月", "action":"补供应商账期年份", "blocking":True,"month":day[:7]})
            return None
    return parsed


def parse_explicit_monthly_bill_label(
    text: str,
    *,
    reference_year: int = 2026, rules=None,
) -> tuple[str, str, str] | None:
    """Parse explicit period supplier bill labels from historical part_purchases / alipay_flows.

    Excludes deposits ('定金'/'预付'), daily single-date purchases ('1月16日'), and non-parts items.
    Returns ``(expense_from, expense_to, cost_component)`` or ``None``.
    """
    clean = str(text or "").split("\n")[0].strip().replace("–","-").replace("—","-")
    from app.services.unified_finance_parameters import bill_rules
    rules = rules or bill_rules(None)
    hits = _materials(str(text or ""),rules)
    if len(hits)!=1 or any(w in str(text or "") for w in rules["月结·不自动分摊"]):
        return None
    if re.search(r"\d{1,2}\s*月\s*\d{1,2}\s*[日号]", clean):
        return None
    comp = next(iter(hits))

    # 1. Explicit full-year label e.g. "2025年玻璃费用-挚乐"
    m_yr = re.search(r"(?<!\d)(202\d)\s*年(?!\s*\d{1,2}\s*月)", clean)
    if m_yr and not re.search(r"(?<!\d)(1[0-2]|0?[1-9])\s*[-~～至到]\s*(1[0-2]|0?[1-9])\s*月", clean):
        yr = int(m_yr.group(1))
        return f"{yr:04d}-01", f"{yr:04d}-12", comp

    # 2. Explicit multi-month range e.g. "3-6月玻璃费用", "12-2月", "3-5月五金灯带采购费", "6-8月五金"
    m_rng = re.search(
        r"(?:(202\d)\s*年\s*)?(?<!\d)(1[0-2]|0?[1-9])\s*(?:月)?\s*[-~～至到]\s*(1[0-2]|0?[1-9])\s*月",
        clean,
    )
    if m_rng:
        y_base = int(m_rng.group(1)) if m_rng.group(1) else reference_year
        m1, m2 = int(m_rng.group(2)), int(m_rng.group(3))
        if m1 > m2:
            y1, y2 = (y_base - 1, y_base) if not m_rng.group(1) else (y_base, y_base + 1)
        else:
            y1 = y2 = y_base
        return f"{y1:04d}-{m1:02d}", f"{y2:04d}-{m2:02d}", comp

    return None


def _list_of_dicts(container: Any, key: str) -> list[dict[str, Any]]:
    if not isinstance(container, dict):
        return []
    val = container.get(key)
    if not isinstance(val, list) or any(not isinstance(x, dict) for x in val):
        return []
    return val


def _collect_monthly_bills(snapshot: dict[str, Any]) -> list[dict[str, Any]]:
    tables = snapshot.get("tables")
    norm = snapshot.get("normalized")
    if not isinstance(norm, dict) or (tables is not None and not isinstance(tables, dict)):
        return []
    tables = tables or {}
    # If core normalized lists are malformed (fuzz/validation tests), defer to engine validator
    for req_key in ("orders", "components", "cash_events", "payments", "allocations", "budgets"):
        raw_seq = norm.get(req_key, [])
        if not isinstance(raw_seq, list) or any(not isinstance(x, dict) for x in raw_seq):
            return []
    year = int(snapshot.get("year") or int(str(snapshot.get("as_of") or "2026")[:4]))
    as_of = str(snapshot.get("as_of") or f"{year}-12-31")

    cash_by_id = {e["id"]: e for e in _list_of_dicts(norm, "cash_events") if "id" in e}
    flows_by_id = {r["id"]: r for r in _list_of_dicts(tables, "alipay_flows") if r.get("id") is not None}
    linked_purchase_ids = {
        r.get("purchase_id")
        for r in _list_of_dicts(tables, "purchase_cost_links")
        if r.get("active") is True
    }
    budget_cash_ids = {
        cid
        for b in _list_of_dicts(norm, "budgets")
        for cid in (b.get("fund_cash_event_ids") or [])
    }

    # Cash events already allocated by earlier single-order / service / salary steps
    payments_map = {p["id"]: p for p in _list_of_dicts(norm, "payments") if "id" in p}
    already_allocated_cash: dict[str, int] = defaultdict(int)
    for alloc in _list_of_dicts(norm, "allocations"):
        p = payments_map.get(alloc.get("payment_id"), {})
        cid = p.get("cash_event_id")
        if cid:
            already_allocated_cash[cid] += int(alloc.get("amount_cents") or 0)
    # Management reserves created from generic pending_review/other flows can be superseded
    reserve_by_cash: dict[str, int] = defaultdict(int)
    for comp in _list_of_dicts(norm, "components"):
        sb = comp.get("source_basis") or {}
        if isinstance(sb, dict) and sb.get("management_reserve") and sb.get("payment_cash_id"):
            reserve_by_cash[sb["payment_cash_id"]] += int(comp.get("estimate_cents") or 0)

    claimed_cash_ids: set[str] = set()
    bills: list[dict[str, Any]] = []

    # 1. Completed supplier_bill_intakes archives (authoritative AI/human-verified intake)
    for item in snapshot.get("supplier_monthly_bill_evidence") or []:
        comp = str(item.get("cost_component") or "").strip()
        if comp not in SUBCOMPONENT_PRICING_FIELDS:
            continue
        exp_from = str(item.get("expense_from") or "").strip()
        exp_to = str(item.get("expense_to") or "").strip()
        months = expand_months(exp_from, exp_to)
        total_cents = money_cents(item.get("total_amount"))
        if not months or total_cents is None or total_cents <= 0:
            continue
        pay_list = []
        valid = True
        for p in item.get("payments") or []:
            eid = f"alipay:{p.get('flow_id')}"
            ev = cash_by_id.get(eid)
            amt = money_cents(p.get("amount"))
            if not ev or ev["amount_cents"] >= 0 or ev.get("kind") == "internal_transfer" or eid in budget_cash_ids:
                valid = False
                break
            if amt is None or amt <= 0:
                valid = False
                break
            non_reserve_used = already_allocated_cash[eid] - reserve_by_cash[eid]
            if non_reserve_used + amt > -ev["amount_cents"]:
                valid = False
                break
            pay_list.append({"cash_event_id": eid, "amount_cents": amt})
        if not valid:
            continue
        for p in pay_list:
            claimed_cash_ids.add(p["cash_event_id"])
        bills.append({
            "bill_key": f"intake-{item['bill_id']}",
            "purchase_no": item.get("bill_no") or f"INTAKE-{str(item['bill_id'])[:8]}",
            "label": f"{item.get('supplier_name') or ''} {exp_from}~{exp_to}",
            "expense_from": exp_from,
            "expense_to": exp_to,
            "all_months": months,
            "subcomponent": comp,
            "total_cents": total_cents,
            "payments": pay_list,
            "source_ref": f"supplier_bill_intakes:{item['bill_id']}",
        })

    # Helper to find the unique dated cash_event for a historical part_purchase in O(1) lookup
    flows_by_no: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for ev in norm.get("cash_events", []):
        if ev.get("transaction_no"):
            flows_by_no[str(ev["transaction_no"])].append(ev)

    flows_by_identity: dict[tuple[str, str, int], list[dict[str, Any]]] = defaultdict(list)
    for fid, raw_flow in flows_by_id.items():
        eid = f"alipay:{fid}"
        ev = cash_by_id.get(eid)
        if not ev or eid in budget_cash_ids or ev.get("kind") == "internal_transfer" or ev["amount_cents"] >= 0:
            continue
        cp_key = str(raw_flow.get("counterparty") or "").strip()
        rmk_key = str(raw_flow.get("remark") or "").strip()
        if cp_key and rmk_key:
            flows_by_identity[(cp_key, rmk_key, -int(ev["amount_cents"]))].append(ev)

    def match_cash_for_purchase(pp: dict[str, Any], amount_cents: int) -> dict[str, Any] | None:
        fno = str(pp.get("alipay_flow_no") or "").strip()
        if fno:
            exact = [
                e for e in flows_by_no.get(fno, [])
                if e["amount_cents"] == -amount_cents
                and e.get("kind") != "internal_transfer"
                and e["id"] not in budget_cash_ids
                and e["id"] not in claimed_cash_ids
            ]
            if len(exact) == 1:
                return exact[0]
        # Fallback for 9c-爱群号 dual-import rows where undated copy held 20260... flow_no
        # while dated original in cash_events has identical counterparty, exact remark & amount
        sup = str(pp.get("supplier") or "").strip()
        mat = str(pp.get("material_name") or "").strip()
        if not sup or not mat:
            return None
        by_identity = [
            e for e in flows_by_identity.get((sup, mat, amount_cents), [])
            if e["id"] not in claimed_cash_ids
        ]
        return by_identity[0] if len(by_identity) == 1 else None

    # 2. Explicit monthly/period bills in part_purchases (unlinked to single order)
    for pp in tables.get("part_purchases", []):
        pid = pp.get("id")
        if pid in linked_purchase_ids or pp.get("related_order_no"):
            continue
        if str(pp.get("payment_status") or "").strip() not in {"paid", "已付款", "已付"}:
            continue
        p_day = str(pp.get("purchase_date") or "")[:10]
        if p_day and p_day > as_of:
            continue
        amt = money_cents(pp.get("amount"))
        if amt is None or amt <= 0:
            continue
        parsed = _label(norm, f"{pp.get('material_name') or ''} {pp.get('remark') or ''}",
                        p_day, f"pp-{pid}")
        if not parsed:
            continue
        exp_from, exp_to, comp = parsed
        months = expand_months(exp_from, exp_to)
        if not months:
            continue
        ev = match_cash_for_purchase(pp, amt)
        if not ev:
            continue
        eid = ev["id"]
        non_reserve_used = already_allocated_cash[eid] - reserve_by_cash[eid]
        if non_reserve_used > 0:
            continue
        claimed_cash_ids.add(eid)
        bills.append({
            "bill_key": f"pp-{pid}",
            "purchase_no": str(pp.get("purchase_no") or f"PP-{pid}"),
            "label": str(pp.get("material_name") or ""),
            "expense_from": exp_from,
            "expense_to": exp_to,
            "all_months": months,
            "subcomponent": comp,
            "total_cents": amt,
            "payments": [{"cash_event_id": eid, "amount_cents": amt}],
            "source_ref": f"part_purchases:{pid}",
        })

    # 3. Explicit multi-month supplier bills in alipay_flows not yet duplicated in part_purchases
    active_orders = {str(o.get("id")) for o in norm.get("orders", [])}
    for fid, raw_flow in sorted(flows_by_id.items()):
        eid = f"alipay:{fid}"
        ev = cash_by_id.get(eid)
        if not ev or eid in claimed_cash_ids or eid in budget_cash_ids or ev.get("kind") == "internal_transfer":
            continue
        if ev["amount_cents"] >= 0:
            continue
        rel = str(raw_flow.get("related_order_no") or "").strip()
        plat = str(raw_flow.get("platform_order_no") or "").strip()
        if rel in active_orders or plat in active_orders:
            continue
        rmk = str(raw_flow.get("remark") or "").strip()
        parsed = _label(norm, rmk, ev.get("date"), eid)
        if not parsed:
            continue
        exp_from, exp_to, comp = parsed
        months = expand_months(exp_from, exp_to)
        if not months:
            continue
        amt = -ev["amount_cents"]
        non_reserve_used = already_allocated_cash[eid] - reserve_by_cash[eid]
        if non_reserve_used > 0:
            continue
        claimed_cash_ids.add(eid)
        bills.append({
            "bill_key": f"flow-{fid}",
            "purchase_no": f"FLOW-{fid}",
            "label": rmk.split("\n")[0][:80],
            "expense_from": exp_from,
            "expense_to": exp_to,
            "all_months": months,
            "subcomponent": comp,
            "total_cents": amt,
            "payments": [{"cash_event_id": eid, "amount_cents": amt}],
            "source_ref": f"alipay_flows:{fid}",
        })

    return bills


def _release_generic_reserve(norm: dict[str, Any], cash_event_id: str, amount_cents: int) -> None:
    """Release generic management_reserve component on cash_event_id in O(N) single pass."""
    if amount_cents <= 0:
        return
    left = amount_cents
    moved_by_comp: dict[str, int] = {}
    remain_by_comp: dict[str, int] = {}
    kept_components: list[dict[str, Any]] = []
    for existing in norm.get("components", []):
        sb = existing.get("source_basis") or {}
        if sb.get("management_reserve") and sb.get("payment_cash_id") == cash_event_id and left > 0:
            cid = existing["id"]
            prev = int(existing.get("estimate_cents") or 0)
            moved = min(prev, left)
            left -= moved
            remain = prev - moved
            moved_by_comp[cid] = moved
            remain_by_comp[cid] = remain
            if remain == 0:
                continue
            existing["estimate_cents"] = existing["conservative_cents"] = remain
        kept_components.append(existing)
    if not moved_by_comp:
        return
    norm["components"] = kept_components
    kept_allocs: list[dict[str, Any]] = []
    for alloc in norm.get("allocations", []):
        cid = alloc.get("component_id")
        if cid in moved_by_comp:
            new_amt = max(0, int(alloc.get("amount_cents") or 0) - moved_by_comp[cid])
            if new_amt <= 0:
                continue
            alloc["amount_cents"] = new_amt
        kept_allocs.append(alloc)
    norm["allocations"] = kept_allocs
    kept_gaps: list[dict[str, Any]] = []
    for gap in norm.get("gaps", []):
        cid = gap.get("component_id")
        if cid in remain_by_comp:
            if remain_by_comp[cid] == 0:
                continue
            gap["reserve_cents"] = remain_by_comp[cid]
        kept_gaps.append(gap)
    norm["gaps"] = kept_gaps


def _weight_lines(order, details, prices):
    """One basis per order. A header is not another item in a split sale."""
    chosen = retained_sku(order, details)
    if chosen.get("uncertain_sku"):
        return [], "已退规格与留存规格未核清"
    if chosen.get("retained_suborder"):
        return [chosen], None
    children = [d for d in details if d.get("sub_order_no") and
                str(d["sub_order_no"]) != str(order.get("order_no"))]
    if (len({str(d["sub_order_no"]) for d in children}) != len(children)
            or (len(details) > 1 and any(d.get("sku_code") and not d.get("sub_order_no") for d in details))):
        return [], "子单编号重复或不全"
    if len(children) > 1:
        if any(d.get("line_status") not in {"paid", "signed", "shipped", "completed", "finished"}
               or d.get("refund_status") == "退款成功" or money_cents(d.get("refund_amount"))
               for d in children) or money_cents(order.get("refund_amount")):
            return [], "组合单有退款或未确认的商品"
        amounts = [money_cents(d.get("amount")) for d in children]
        if (any(x is None or x < 0 for x in amounts)
                or sum(amounts) != money_cents(order.get("paid_amount"))):
            return [], "子单金额与整单实付不符"
        lines = children
    elif str(order.get("sku_code") or "").strip() in prices:
        lines = [order]
    else:
        lines = children or [d for d in details if d.get("sku_code")]
        if not lines:
            return [], None
        if len(lines) != 1 or lines[0].get("line_status") in {"cancelled","closed"} or lines[0].get("refund_status") == "退款成功":
            return [], "没有唯一有效的配件规格"
        if (positive_quantity(lines[0].get("qty")) or 0) > 1:
            return [], "主规格缺价，子单件数无法证明实际用量"
    if any(str(d.get("sku_code") or "").strip() not in prices or
           not positive_quantity(d.get("qty")) for d in lines):
        return [], "规格成本或数量不完整"
    return lines, None


def apply_monthly_supplier_bills(snapshot: dict[str, Any]) -> list[dict[str, Any]]:
    """Apply proportional order-month allocation for monthly accessory bills."""
    norm = snapshot.get("normalized")
    tables = snapshot.get("tables") or {}
    if not isinstance(norm, dict):
        return []

    bills = _collect_monthly_bills(snapshot)
    if not bills:
        return []

    year = int(snapshot.get("year") or int(str(snapshot.get("as_of") or "2026")[:4]))
    # The same run also builds historical_months. The approved opening year
    # stays fixed when the reporting year changes.
    first = (snapshot.get("scope") or {}).get("financial_history_start_year", year)
    if type(first) is not int or not 2000 <= first <= year:
        raise ValueError("invalid_financial_history_start_year")
    cutoff = min(str(snapshot.get("as_of") or "")[:7], f"{year:04d}-12")

    psc_by_sku = {
        str(r["sku_code"]): r
        for r in tables.get("pricing_sku_costs", [])
        if r.get("sku_code")
    }
    if not psc_by_sku:
        # Without SKU subcomponent estimates, only prior-year exclusion can be deterministically cleared
        psc_by_sku = {}

    raw_orders_by_no = {str(r.get("order_no")): r for r in tables.get("orders", []) if r.get("order_no")}
    details_by_order: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for d in tables.get("order_details", []):
        if d.get("source") == "import" and not d.get("bom_material_code") and d.get("order_no"):
            details_by_order[str(d["order_no"])].append(d)

    norm_orders_by_id = {str(o["id"]): o for o in norm.get("orders", [])}
    order_ids_by_month: dict[str, list[str]] = defaultdict(list)
    for oid in sorted(norm_orders_by_id):
        m_key = str(norm_orders_by_id[oid].get("month") or "")
        if m_key:
            order_ids_by_month[m_key].append(oid)
    rule_by_order = {
        str(r["order_id"]): r
        for r in norm.get("order_rule_rows", [])
        if isinstance(r, dict) and r.get("order_id")
    }
    components_by_id = {c["id"]: c for c in norm.get("components", [])}
    cash_by_id = {e["id"]: e for e in norm.get("cash_events", [])}
    payments_by_id = {p["id"]: p for p in norm.get("payments", [])}

    # Track already-settled pricing fields per order (from single-order purchase_cost_links)
    covered_fields_by_order: dict[str, set[str]] = defaultdict(set)
    for cid, comp in components_by_id.items():
        if not cid.startswith("order:") or not cid.endswith(":parts"):
            continue
        oid = cid.split(":")[1]
        for act in comp.get("actuals") or []:
            ev = act.get("evidence") or {}
            orig = ev.get("original") or {}
            sub = str(orig.get("component") or "").strip()
            if sub:
                covered_fields_by_order[oid].add(sub)

    seen_gaps = set()

    def hold(oid, reason):
        if oid not in seen_gaps:
            seen_gaps.add(oid)
            norm.setdefault("gaps", []).append({
                "id": "monthly_weight:" + oid, "code": "monthly_weight_unproven",
                "message": f"{oid} {reason}，保留整单配件费用，不按不明件数拆分",
                "month": norm_orders_by_id[oid].get("month"), "blocking": True,
                "action": "核实订单实际用量、子单规格及已经包含的配件费用",
            })
        return 0, []

    def unsettled_subcomponent_estimate(oid: str, fields: tuple[str, ...]) -> tuple[int, list[str]]:
        rr = rule_by_order.get(oid)
        if rr is not None:
            if rr.get("effective_mode") != "常规五分项" or not rr.get("operands", {}).get("五分项预估齐全"):
                return 0, []
        comp = components_by_id.get(f"order:{oid}:parts")
        if not comp:
            return 0, []
        est_cap = int(comp.get("estimate_cents") or 0)
        if est_cap <= 0:
            return 0, []
        # Skip orders where whole parts actual was already manually confirmed
        if comp.get("actuals") and not all(
            (a.get("evidence") or {}).get("source") in {"verified_purchase_cost_link", "verified_monthly_supplier_bill"}
            for a in comp["actuals"]
        ):
            return 0, []
        already_used_span = sum(int(a.get("quantity") or 0) for a in (comp.get("actuals") or []))
        avail_span = est_cap - already_used_span
        if avail_span <= 0:
            return 0, []

        active_fields = [f for f in fields if f not in covered_fields_by_order[oid]]
        if not active_fields:
            return 0, []

        raw = raw_orders_by_no.get(oid) or {}
        details = details_by_order.get(oid, [])
        if not any((money_cents(psc_by_sku.get(str(d.get("sku_code") or "").strip(), {}).get(f)) or 0) > 0
                   for d in [raw, *details] for f in active_fields):
            return 0, []
        lines, problem = _weight_lines(raw, details, psc_by_sku)
        if problem:
            return hold(oid, problem)
        sub_cents = 0
        used_f = []
        for line in lines:
            psc = psc_by_sku[str(line["sku_code"]).strip()]
            for f in active_fields:
                value = money_cents(psc.get(f)) or 0
                if value < 0:
                    return hold(oid, "配件单价为负")
                if value:
                    sub_cents += value * positive_quantity(line["qty"])
                    if f not in used_f:
                        used_f.append(f)
        if sub_cents > avail_span:
            return hold(oid, "分项用量超过尚未覆盖的配件预估")
        return sub_cents, used_f

    allocation_rows: list[dict[str, Any]] = []
    accounted_by_cash: dict[str, int] = defaultdict(int)

    for bill in bills:
        all_months = bill["all_months"]
        included = [m for m in all_months if f"{first:04d}-01" <= m <= cutoff]
        prior_months = [m for m in all_months if m < f"{first:04d}-01"]
        total_cents = int(bill["total_cents"])

        if prior_months and len(prior_months) == len(all_months):
            # 100% prior-year bill (e.g. 2025年玻璃费用-挚乐): 0 cents enter 2026 P&L!
            for p in bill["payments"]:
                eid = p["cash_event_id"]
                amt = int(p["amount_cents"])
                ev = cash_by_id[eid]
                if ev.get("source_category") in {None, "", "customer_payment", "pending_review", "other"}:
                    ev["source_category"] = "parts"
                _release_generic_reserve(norm, eid, amt)
                norm.setdefault("period_expense_candidates", []).append({
                    "id": f"prior-year-bill:{bill['bill_key']}:{eid}",
                    "month": ev["date"][:7],
                    "category": f"{prior_months[0][:4]}年历史账期配件结算",
                    "amount_cents": amt,
                    "cash_event_id": eid,
                    "source_id": bill["source_ref"],
                    "deduplication_confirmed": True,
                    "order_allocation_confirmed": True,
                    "treatment": f"属{bill['expense_from']}~{bill['expense_to']}历史账期费用，不计入{year}年损益",
                })
                accounted_by_cash[eid] += amt
            norm.setdefault("manual_decisions", []).append({
                "source_id": bill["source_ref"],
                "decision": "prior_year_supplier_bill_excluded_from_report_year",
                "bill_period": f"{bill['expense_from']}~{bill['expense_to']}",
                "excluded_cents": total_cents,
                "report_year": year,
            })
            continue

        if not included:
            continue

        # Allocate each calendar year's original slice independently. Later
        # orders cannot dilute the prior year's weights. Consume cash once.
        slices = []
        outside = prior_months
        for yyyy in sorted({m[:4] for m in included}):
            months_in_year = [m for m in included if m[:4] == yyyy]
            start = all_months.index(months_in_year[0])
            stop = start + len(months_in_year)
            in_year_cents = (half_up_cents(total_cents * stop, len(all_months))
                             - half_up_cents(total_cents * start, len(all_months)))
            if in_year_cents <= 0:
                continue
            fields = SUBCOMPONENT_PRICING_FIELDS[bill["subcomponent"]]
            order_estimates: dict[str, int] = {}
            order_fields_used: dict[str, list[str]] = {}
            candidate_oids = sorted({oid for m_key in months_in_year for oid in order_ids_by_month.get(m_key, ())})
            for oid in candidate_oids:
                est_val, used_f = unsettled_subcomponent_estimate(oid, fields)
                if est_val > 0:
                    order_estimates[oid] = est_val
                    order_fields_used[oid] = used_f

            if not order_estimates:
                # An uncovered year is not a payment for a different year.
                if len({m[:4] for m in included}) > 1:
                    norm.setdefault("gaps", []).append(dict(
                        id=f"bill_scope:{bill['bill_key']}:{yyyy}", code="monthly_weight_unproven",
                        month=months_in_year[0], blocking=True, message="跨年账单缺当年分摊依据，保留原预估",
                        action="核该年度订单用量和供应商明细，不能挪至其他年度"))
                # Keep completed earlier years. Stop here so the unresolved
                # payment cannot be consumed by a later calendar year.
                break
            slices.append((months_in_year, start, stop, in_year_cents, order_estimates, order_fields_used))
        if not slices:
            continue
        excluded_prior_cents = half_up_cents(total_cents * len(prior_months), len(all_months))
        # A later month's share is still an advance, never a prior-year clearing.
        payable_now = excluded_prior_cents + sum(part[3] for part in slices)
        applied_targets: list[tuple[str, int]] = []
        first_row = len(allocation_rows)
        for months_in_year, start, stop, in_year_cents, order_estimates, order_fields_used in slices:
            total_est_cents = sum(order_estimates.values())
            ops = allocation_operands(in_year_cents, order_estimates)
            purchase_group_id = f"monthly-bill:{bill['bill_key']}"

            # Feishu ranks residual cents within a purchase line. Two years
            # have separate denominators and must not compete for those cents.
            if all_months[0][:4] != all_months[-1][:4]:
                purchase_group_id += ":" + months_in_year[0][:4]

            # Apply cent-conserving allocations to each covered order's parts component
            for oid in sorted(order_estimates):
                op = ops[oid]
                e_i = order_estimates[oid]
                a_i = op["allocated_cents"]
                link_key = f"monthly:{bill['bill_key']}:{oid}"
                comp = components_by_id[f"order:{oid}:parts"]
                est_total = int(comp["estimate_cents"])
                if int(comp.get("quantity") or 1) == 1 and not comp.get("actuals"):
                    comp["quantity"] = max(1, est_total)
                    comp.setdefault("source_basis", {})["coverage_unit"] = "原预估金额分；不是产品件数"
                cursor = max((int(a["start"]) + int(a["quantity"]) for a in (comp.get("actuals") or [])), default=0)

                row_id = f"purchase-allocation:{link_key}"
                comp.setdefault("actuals", []).append({
                    "id": f"purchase-cost:{link_key}",
                    "start": cursor,
                    "quantity": e_i,
                    "amount_cents": a_i,
                    "final": True,
                    "evidence": {
                        "source": "verified_monthly_supplier_bill",
                        "link_key": link_key,
                        "bill_source": bill["source_ref"],
                        "bill_period": f"{bill['expense_from']}~{bill['expense_to']}",
                        "in_year_months": months_in_year,
                        "formula_id": row_id,
                        "original": {"component": bill["subcomponent"]},
                    },
                })
                covered_fields_by_order[oid].update(order_fields_used[oid])
                applied_targets.append((comp["id"], a_i))

                allocation_rows.append({
                    "id": row_id,
                    "link_key": link_key,
                    "purchase_id": purchase_group_id,
                    "bill_total_cents": total_cents, "period_count": len(all_months),
                    "period_start": start, "period_stop": stop,
                    "purchase_no": f"{bill['purchase_no']}（{bill['expense_from']}~{bill['expense_to']}）",
                    "order_id": oid,
                    "month": norm_orders_by_id[oid]["month"],
                    "category": "parts",
                    "component_id": comp["id"],
                    "applied_component_id": comp["id"],
                    "subcomponent": bill["subcomponent"],
                    "quantity": f"{e_i / 100:.2f}",
                    "purchase_quantity": f"{total_est_cents / 100:.2f}",
                    "replaced_estimate_cents": e_i,
                    "original_estimate_cents": est_total,
                    "payment_allocated_cents": 0,
                    "status": "applied",
                    "reason": None,
                    **op,
                })

        # Reconcile payments: prior-year share cleared first, remaining paid amount allocated to orders
        prior_left = excluded_prior_cents
        target_idx = 0
        target_rem = applied_targets[0][1] if applied_targets else 0

        for p in bill["payments"]:
            eid = p["cash_event_id"]
            flow_left = min(payable_now, int(p["amount_cents"]))
            payable_now -= flow_left
            if flow_left <= 0:
                continue
            ev = cash_by_id[eid]
            if ev.get("source_category") in {None, "", "customer_payment", "pending_review", "other"}:
                ev["source_category"] = "parts"
            _release_generic_reserve(norm, eid, flow_left)

            if prior_left > 0 and flow_left > 0:
                clr = min(prior_left, flow_left)
                prior_left -= clr
                flow_left -= clr
                accounted_by_cash[eid] += clr
                norm.setdefault("period_expense_candidates", []).append({
                    "id": f"cross-year-excluded:{bill['bill_key']}:{eid}",
                    "month": ev["date"][:7],
                    "category": f"跨期账单{outside[0][:4]}年部分剔除",
                    "amount_cents": clr,
                    "cash_event_id": eid,
                    "source_id": bill["source_ref"],
                    "deduplication_confirmed": True,
                    "order_allocation_confirmed": True,
                    "treatment": f"跨年账单({bill['expense_from']}~{bill['expense_to']})剔除{','.join(outside)}部分，不计入{year}年损益",
                })

            pid = f"payment:{eid}"
            if flow_left > 0 and pid not in payments_by_id:
                pay_obj = {"id": pid, "cash_event_id": eid, "refund_cash_event_ids": []}
                norm.setdefault("payments", []).append(pay_obj)
                payments_by_id[pid] = pay_obj

            seq = 0
            while flow_left > 0 and target_idx < len(applied_targets):
                if target_rem == 0:
                    target_idx += 1
                    if target_idx < len(applied_targets):
                        target_rem = applied_targets[target_idx][1]
                    continue
                comp_id, _ = applied_targets[target_idx]
                take = min(flow_left, target_rem)
                flow_left -= take
                target_rem -= take
                allocation_rows[first_row + target_idx]["payment_allocated_cents"] += take
                accounted_by_cash[eid] += take
                seq += 1
                norm.setdefault("allocations", []).append({
                    "id": f"allocation:monthly:{bill['bill_key']}:{eid}:{seq}",
                    "payment_id": pid,
                    "component_id": comp_id,
                    "amount_cents": take,
                })
                if target_rem == 0:
                    target_idx += 1
                    if target_idx < len(applied_targets):
                        target_rem = applied_targets[target_idx][1]

    # Reduce or remove prior unconfirmed overlap candidates on those cash events
    if accounted_by_cash:
        kept_candidates = []
        for cand in norm.get("period_expense_candidates", []):
            eid = cand.get("cash_event_id")
            if not cand.get("deduplication_confirmed") and eid in accounted_by_cash and cand.get("amount_cents") is not None:
                rem = max(0, int(cand["amount_cents"]) - accounted_by_cash[eid])
                if rem == 0:
                    continue
                cand = {**deepcopy(cand), "amount_cents": rem}
            kept_candidates.append(cand)
        norm["period_expense_candidates"] = kept_candidates

        fully_covered_cash = {
            eid for eid, amt in accounted_by_cash.items()
            if eid in cash_by_id and amt == -int(cash_by_id[eid]["amount_cents"])
        }
        if fully_covered_cash:
            drop_gap_ids = {f"expense_allocation_required:{eid}" for eid in fully_covered_cash}
            norm["gaps"] = [g for g in norm.get("gaps", []) if g.get("id") not in drop_gap_ids]

    return allocation_rows
