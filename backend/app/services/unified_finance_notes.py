"""One editable note, versioned review and conservative shadow-only application.

A note can classify a real paid reserve or allocate that exact payment to an
existing obligation. It cannot invent amounts, mark invoices final, change old
business rows, delete evidence or turn a payment method into a purchase purpose.
No function commits a Session. Feishu is read only here; the release owner writes
result/status projections after independent formula verification.
"""
from __future__ import annotations

import copy
import unicodedata
import re
from collections import defaultdict
from contextlib import closing

from sqlalchemy import literal_column, select

from app.models.unified_finance import UnifiedFinanceBatch, UnifiedFinanceControl, UnifiedFinanceNote, UnifiedFinanceRow
from app.services import unified_finance_catalog as catalog
from app.services import unified_finance_store as store
from app.services.unified_finance_feishu import ShadowFeishu, scalar, read_many

PROCESSOR_VERSION = "finance-note-v2"
ALIASES = {
    "AI与软件": ("AI与软件", "AI软件", "软件订阅", "AI费用", "ChatGPT", "Claude", "API费用"),
    "营销推广": ("营销推广", "推广费", "广告费"), "品牌支出": ("品牌支出", "品牌费用"),
    "样品开发": ("样品开发", "样品费", "开发费"), "人工费用": ("人工费用", "工资", "人员费用"),
    "房租": ("房租", "租金"), "wood": ("木作", "工厂货款"), "parts": ("配件", "材料费", "材料"),
    "packing": ("打包", "包装费"), "logistics": ("物流", "运费"), "install": ("安装", "送装"),
    "aftersales": ("售后", "赔付"), "tax": ("税费", "缴税"), "refund": ("退款",),
    "internal_transfer": ("内部转账", "账户互转"),
}
ORDER_CATEGORIES = {"wood", "parts", "packing", "logistics", "install", "aftersales", "tax"}


def _record(db, batch_id, table_key, row_id):
    if table_key == "months":
        historical = db.scalar(select(UnifiedFinanceRow).where(UnifiedFinanceRow.batch_id == batch_id,
            UnifiedFinanceRow.table_key == "historical_months", UnifiedFinanceRow.row_id == str(row_id)))
        if historical is not None:
            return historical
    if table_key == "calculation_02":
        order_row = db.scalar(select(UnifiedFinanceRow).where(UnifiedFinanceRow.batch_id == batch_id,
            UnifiedFinanceRow.table_key == "orders", UnifiedFinanceRow.row_id == str(row_id)))
        if order_row is not None:
            return order_row
    return db.scalar(select(UnifiedFinanceRow).where(UnifiedFinanceRow.batch_id == batch_id,
        UnifiedFinanceRow.table_key == table_key, UnifiedFinanceRow.row_id == str(row_id)))


def _cash_id(payload):
    for value in (payload.get("cash_event_id"), (payload.get("source_basis") or {}).get("payment_cash_id"),
                  payload.get("id"), payload.get("source_id")):
        if isinstance(value, str):
            if re.fullmatch(r"alipay:\d+", value):
                return value
            if re.fullmatch(r"alipay_flows:\d+", value):
                return "alipay:" + value.split(":")[1]
    return None


def _anchor(event):
    return {key: event.get(key) for key in ("id", "source_id", "account_id", "date", "amount_cents")}


def _put_control(db, key, payload, revision=0):
    row = store.control(db, key, lock=True)
    if row is None:
        row = UnifiedFinanceControl(key=key, revision=revision, payload=copy.deepcopy(payload))
        db.add(row)
    else:
        row.payload = copy.deepcopy(payload)
        row.revision = revision
    db.flush()
    return row


def _issue_control(db, key, payload, revision=0):
    """New/changed sync uncertainty invalidates even an in-flight publish CAS."""
    previous = store.control(db, key, lock=True)
    if previous is None or previous.payload != payload:
        row = _put_control(db, key, payload, revision)
        store.bump_note_revision(db)
        return row
    return previous


def save_note(db, *, batch_id, table_key, row_id, note, expected_revision, author,
              origin="erp", force_revision=False):
    if origin not in {"erp", "feishu"} or not isinstance(note, str) or len(note) > 4000:
        raise ValueError("invalid_note_input")
    batch = db.get(UnifiedFinanceBatch, batch_id)
    original = _record(db, batch_id, table_key, row_id)
    if not batch or not original:
        raise ValueError("note_source_record_missing")
    payload = original.payload
    component = None
    for key in (payload.get("component_id"), payload.get("id"), payload.get("source_id"), row_id):
        if key:
            found = _record(db, batch_id, "input_components", str(key))
            if found:
                component = found.payload
                break
    cash_id = _cash_id(component or {}) or _cash_id(payload)
    cash = _record(db, batch_id, "input_cash_events", cash_id) if cash_id else None
    order_anchor = None
    if table_key in {"orders", "calculation_02", "return_disposals"} and isinstance(payload, dict) and "gross_cents" in payload:
        order_anchor = {"id": str(row_id), "gross_cents": payload.get("gross_cents"),
                        "refund_cents": payload.get("refund_cents", 0)}
    context = {"batch_id": batch_id, "table_key": table_key, "row_id": str(row_id),
        "source_version": batch.source_version, "original_row_hash": original.content_hash,
        "component_id": component.get("id") if component else None,
        "cash_id": cash_id, "cash_anchor": _anchor(cash.payload) if cash else None,
        "order_anchor": order_anchor}
    row = store.add_note(db, table_key=table_key, row_id=str(row_id), note=note.strip(),
        expected_revision=expected_revision, author=author, origin=origin, force_revision=force_revision)
    existing = store.control(db, f"note_context:{row.id}")
    if existing is None:
        _put_control(db, f"note_context:{row.id}", context, row.revision)
    elif (existing.payload.get("cash_anchor") != context["cash_anchor"]
          or existing.payload.get("order_anchor") != context.get("order_anchor")):
        # Re-submitting unchanged text is not silent approval of changed money.
        raise ValueError("note_anchor_changed_reaffirm_with_new_revision")
    return row


def _latest(db, table_key=None):
    statement = select(UnifiedFinanceNote)
    if table_key is not None:
        statement = statement.where(UnifiedFinanceNote.table_key == table_key)
    rows = db.scalars(statement.order_by(UnifiedFinanceNote.id)).all()
    return {(r.table_key, r.row_id): r for r in rows}


def _parse(text, order_ids, mapping=None):
    categories = [name for name, aliases in (ALIASES if mapping is None else mapping).items()
                  if any(alias.casefold() in text.casefold() for alias in aliases)]
    orders = [oid for oid in order_ids if re.search(r"(?<![A-Za-z0-9])" + re.escape(oid) + r"(?![A-Za-z0-9])", text)]
    months = set(re.findall(r"(?<!\d)(20\d{2}-(?:0[1-9]|1[0-2]))(?!\d)", text))
    months.update(f"{year}-{int(month):02d}" for year, month in re.findall(r"(20\d{2})年\s*(1[0-2]|[1-9])月", text))
    return categories, orders, sorted(months)


def _fixed_candidates(normalized, category, month):
    result = []
    for fixed in normalized.get("fixed_expenses", []):
        if category not in str(fixed.get("category")) or not fixed.get("active_from_month", fixed["start_month"]) <= month <= fixed.get("active_until_month", fixed["end_month"]):
            continue
        amount = fixed.get("amount_cents")
        if type(amount) is not int:
            continue
        if fixed.get("frequency") == "total":
            sy, sm = map(int, fixed["start_month"].split("-")); ey, em = map(int, fixed["end_month"].split("-"))
            count = (ey - sy) * 12 + em - sm + 1
            base, tail = divmod(amount, count)
            amount = base + (tail if month == fixed["end_month"] else 0)
        result.append({"id": f"fixed:{fixed['id']}:{month}", "limit_cents": amount})
    return result


def _limit(component):
    actuals = component.get("actuals", [])
    total = sum(a["amount_cents"] for a in actuals)
    if component.get("quantity") == 1 and any(a.get("final") for a in actuals):
        return total
    known = [v for v in (component.get("estimate_cents"), component.get("conservative_cents")) if type(v) is int]
    return max(known + [total]) if known else None


def _apply_one(snapshot, note, context):
    outcome = {"id": f"note:{note.id}", "note_id": note.id, "row_id": note.row_id,
        "table_key": note.table_key, "row_version": note.revision, "state": "needs_detail",
        "note_text": note.note, "note_origin": note.origin,
        "reason": "请在同一列写清这笔钱实际买了什么；支付方式不能代替用途。",
        "action": "仍只填写你的备注，例如：AI软件订阅；或订单号+物流费。", "cost_change_cents": 0,
        "source_version": snapshot.get("financial_source_version", snapshot.get("source_version")), "processor_version": PROCESSOR_VERSION,
        "financial_reconciliation_complete": False}
    if not note.note.strip():
        return {**outcome, "state": "withdrawn", "reason": "备注已撤回，本次按原始来源重新计算。", "action": "需要调整时仍填写同一列。"}
    n = snapshot["normalized"]
    if note.table_key == "return_disposals":
        from app.services.unified_finance_return_disposal import apply_return_disposal_override
        oid = str(note.row_id)
        order_fact = next((o for o in n.get("orders", []) if str(o.get("id")) == oid), None)
        refund_total = sum(int(r.get("amount_cents") or 0) for r in n.get("refunds", []) if str(r.get("order_id")) == oid)
        current_anchor = ({"id": oid, "gross_cents": order_fact.get("gross_cents"), "refund_cents": refund_total}
                          if order_fact else None)
        if not context or not context.get("order_anchor") or current_anchor != context.get("order_anchor"):
            return {**outcome, "state": "stale_source",
                    "reason": "该退货单实付或有效退款金额发生变化，原处置备注暂停套用。",
                    "action": "请在《退货实物处置台账》核对最新金额后重新确认【你的备注】。"}
        applied, delta, msg = apply_return_disposal_override(
            n, oid, note.note, origin=note.origin, note_id=note.id)
        if not applied:
            return {**outcome, "reason": msg,
                    "action": "请在【你的备注】填：现货重发(可附单号) / 特价变现 金额 / 报废(或抵厂 金额) / 待处置。"}
        return {**outcome, "state": "applied_to_preview", "category": "退货实物处置",
                "cost_change_cents": delta, "reason": msg, "action": "等待新批次飞书公式验算。"}
    if note.table_key in {"orders", "calculation_02"} or (context and context.get("order_anchor")):
        from app.services.unified_finance_order_rules import VALID_MODES, apply_order_mode_override
        raw_text = note.note.strip()
        candidate_mode = raw_text.split(":", 1)[1].strip() if raw_text.startswith("模式:") else (
            raw_text.split("：", 1)[1].strip() if raw_text.startswith("模式：") else raw_text)
        if note.table_key == "calculation_02" or candidate_mode in VALID_MODES:
            oid = str(note.row_id)
            rule_info = next((r for r in n.get("order_rule_rows", []) if str(r.get("order_id")) == oid), None)
            if note.origin == "feishu" and note.table_key == "calculation_02" and rule_info is not None:
                rule_info["feishu_manual_mode"] = raw_text
            if candidate_mode not in VALID_MODES:
                if rule_info is not None:
                    rule_info["allow_manual_mode"] = 0
                return {**outcome, "reason": f"未识别的计价模式「{raw_text}」，保持系统原模式。",
                        "action": "请填写9种标准模式名称之一（如：片段比例85%、常规五分项、纯实账直取、免商品本体）。"}
            order_fact = next((o for o in n.get("orders", []) if str(o.get("id")) == oid), None)
            refund_total = sum(int(r.get("amount_cents") or 0) for r in n.get("refunds", []) if str(r.get("order_id")) == oid)
            current_anchor = ({"id": oid, "gross_cents": order_fact.get("gross_cents"), "refund_cents": refund_total}
                              if order_fact else None)
            if not context or not context.get("order_anchor") or current_anchor != context.get("order_anchor"):
                if rule_info is not None:
                    rule_info["allow_manual_mode"] = 0
                return {**outcome, "state": "stale_source",
                        "reason": "订单实付或退款金额发生变化，原人工指定模式暂停套用。",
                        "action": "核对最新实付与退款后重新确认计价模式。"}
            applied, delta, msg = apply_order_mode_override(
                n, oid, candidate_mode, origin=note.origin, note_id=note.id)
            if not applied:
                if rule_info is not None:
                    rule_info["allow_manual_mode"] = 0
                return {**outcome, "reason": msg, "action": "核对该订单已核销分项或补齐实收凭证。"}
            return {**outcome, "state": "applied_to_preview", "category": candidate_mode,
                    "cost_change_cents": delta, "reason": msg, "action": "等待新批次飞书公式验算。"}
    if not context or not context.get("cash_anchor"):
        return {**outcome, "reason": "该行没有可绑定的真实付款；保存了备注，但不能据此制造金额或已付状态。",
                "action": "在对应的原始支出行备注，或补实际付款与订单凭证。"}
    cash = next((e for e in n.get("cash_events", []) if e["id"] == context.get("cash_id")), None)
    if cash is None or _anchor(cash) != context["cash_anchor"]:
        return {**outcome, "state": "stale_source", "reason": "原流水金额、账户或日期发生变化，原备注尚未套到新记录。",
                "action": "核对变更后的原流水，重新确认同一列备注。"}
    if context.get("cross_entry_conflict"):
        return {**outcome, "state":"needs_detail", "reason":"同一流水有不同备注，保留原费用，未采用任何一份。",
                "action":"核对后只保留一份备注，或让两处内容一致。"}
    text = unicodedata.normalize("NFKC", note.note)
    compact = re.sub(r"[\s\u200b-\u200f\ufeff]+", "", text)
    master = n.get("master_controls")
    if master is not None:
        blockers = [w for key in ("否定疑问", "撤销退款", "拆分金额") for w in master["guards"][key]]
    else:
        blockers = ("不是", "不要", "不属于", "别归", "可能", "不确定", "?", "非", "疑似", "取消", "已退", "一半", "待核", "部分", "撤销")
    if any(word in compact for word in blockers):
        return {**outcome, "reason": "备注包含否定或尚不确定的用途、退回或拆分，未自动确认分类。"}
    if re.search(r"(?:[¥￥]\d|[0-9一二三四五六七八九十百千万半两]+(?:[元块角%成]|/\d)|金额\D*\d)", compact):
        return {**outcome, "reason":"备注含金额或比例，需核实整笔用途及分配，保留原预留。"}
    categories, orders, months = _parse(text, {o["id"] for o in n.get("orders", [])},
                                        master["aliases"] if master is not None else None)
    # Remove only an identified order reference and complete accounting months.
    # An unlabelled number may be a partial amount or an unknown order.
    remainder = text
    for oid in orders:
        remainder = re.sub(r"(?<![A-Za-z0-9])" + re.escape(oid) + r"(?![A-Za-z0-9])", "", remainder)
    remainder = re.sub(r"(?<!\d)20\d{2}(?:-(?:0[1-9]|1[0-2])|年\s*(?:1[0-2]|[1-9])月)(?!\d)", "", remainder)
    if re.search(r"\d", remainder):
        return {**outcome, "reason": "备注有未对应的数字，先核实金额或订单，保留原预留。"}
    if len(categories) != 1:
        return {**outcome, "reason": "备注包含多个费用类别，需要明确各自金额。" if categories else outcome["reason"],
                "action": "在同一列写清单一用途；多用途写明各项金额和订单，系统会保留未核部分。"}
    category = categories[0]
    if category == "internal_transfer":
        if cash.get("kind") == "internal_transfer" and cash.get("transfer_id"):
            return {**outcome, "state": "already_matched", "reason": "两端同号反向流水已配平，没有增加费用。", "action": "无需重复填写。"}
        return {**outcome, "reason": "尚缺另一账户同号反向流水，不能仅凭备注把支出删掉。", "action": "补对应账户流水后重新核对。"}
    if category == "refund":
        return {**outcome, "reason": "退款必须关联原订单和原付款，不能改成普通资金往来或凭备注冲利润。",
                "action": "在同一列补原订单号及退款对应的原付款凭证。"}
    if cash["amount_cents"] >= 0 or cash.get("kind") == "internal_transfer":
        return {**outcome, "reason": "这不是可直接确认费用的对外支出，未更改收入或内部转账。", "action": "核对对应原始支出。"}
    candidates = [c for c in n.get("components", []) if (c.get("source_basis") or {}).get("payment_cash_id") == cash["id"]
                  and (c.get("source_basis") or {}).get("management_reserve")]
    chosen = [c for c in candidates if c["id"] == context.get("component_id")]
    if len(chosen) == 1:
        candidates = chosen
    if not candidates and category in {"房租", "人工费用"}:
        # Known payroll/rent was intentionally never duplicated as a generic
        # reserve. A note can settle its existing obligation with this real cash.
        matches = [c for c in n.get("period_expense_candidates", []) if c.get("cash_event_id") == cash["id"]
            and c.get("category") == category and c.get("amount_cents") == -cash["amount_cents"]]
        options = _fixed_candidates(n, category, months[0]) if len(months) == 1 else []
        if len(matches) != 1 or len(options) != 1:
            return {**outcome, "reason": "房租/工资已有预留，但月份或原费用对象尚未唯一对应，未再加成本。",
                    "action": "在同一列写清费用月份和对象。"}
        dest = options[0]
        existing_payments = [p for p in n.get("payments", []) if p.get("cash_event_id") == cash["id"]]
        already = sum(a["amount_cents"] for a in n.get("allocations", []) if a["component_id"] == dest["id"])
        amount = -cash["amount_cents"]
        if existing_payments or already + amount > dest["limit_cents"]:
            return {**outcome, "reason": "这笔付款已有分配，或超过原房租/工资剩余额，未重复核销。",
                    "action": "核对原付款分配与实际月份金额。"}
        pid = f"note-payment:{cash['id']}"
        n.setdefault("payments", []).append({"id": pid, "cash_event_id": cash["id"], "refund_cash_event_ids": []})
        n.setdefault("allocations", []).append({"id": f"note-allocation:{cash['id']}", "payment_id": pid,
            "component_id": dest["id"], "amount_cents": amount, "note_id": note.id})
        matches[0].update(deduplication_confirmed=True, treatment="existing_fixed_cost_payment_allocated", note_id=note.id)
        resolved_gap_id = "expense_allocation_required:" + matches[0]["id"]
        n["gaps"] = [gap for gap in n.get("gaps", []) if gap.get("id") != resolved_gap_id]
        return {**outcome, "state": "applied_to_preview", "category": category, "component_id": dest["id"],
            "reason": "真实付款已核销原房租/工资，成本金额没有增加。", "action": "等待新批次公式验算。"}
    if len(candidates) != 1:
        return {**outcome, "reason": "这笔付款没有唯一待核费用范围，可能已核销或拆分；未再加一笔。",
                "action": "查看原付款分配，补明确订单和费用范围。"}
    source = candidates[0]
    amount = _limit(source)
    if amount is None:
        return {**outcome, "reason": "原费用金额未知，备注不能代替金额凭证。"}
    destination = None
    if category in ORDER_CATEGORIES:
        if len(orders) != 1:
            return {**outcome, "reason": "这是按订单归属的费用，尚未明确唯一订单。",
                    "action": "在同一列补完整订单号和费用类别。"}
        options = [c for c in n.get("components", []) if c.get("order_id") == orders[0] and c["category"] == category]
        if len(options) == 1:
            destination = {"id": options[0]["id"], "limit_cents": _limit(options[0])}
    elif category in {"房租", "人工费用"}:
        if len(months) != 1:
            return {**outcome, "reason": "已有房租/工资预留，不能再记一遍；需要明确费用所属月份。",
                    "action": "同一列补如2026-03房租；多人或跨期还需写明对象与各期金额。"}
        options = _fixed_candidates(n, category, months[0])
        if len(options) == 1:
            destination = options[0]
    else:
        source["category"] = category
        source["source_basis"] = {**source["source_basis"], "note_id": note.id,
                                  "classification_confirmed": True, "classification_basis": "user_note"}
        for gap in n.get("gaps", []):
            if gap.get("component_id") == source["id"] and gap["code"] == "expense_category_unverified":
                gap["code"] = "expense_documentation_pending"
                gap["message"] = "用途已按人工说明分类，原始支出保留；金额及付款不重复增加"
        return {**outcome, "state": "applied_to_preview", "category": category, "component_id": source["id"],
                "reason": f"已按你的说明归入{category}，原金额不变；等待新批次验算。",
                "action": "无需再填；新批次完成后查看处理结果。"}
    if destination is None or destination["limit_cents"] is None:
        return {**outcome, "reason": "没有找到唯一、金额明确的原费用项目，未强行分配。",
                "action": "补精确订单/工资对象及费用范围；原预留继续保留。"}
    old = [a for a in n.get("allocations", []) if a["component_id"] == source["id"]]
    paid = sum(a["amount_cents"] for a in old)
    existing = sum(a["amount_cents"] for a in n.get("allocations", []) if a["component_id"] == destination["id"])
    if paid != amount or existing + amount > destination["limit_cents"]:
        return {**outcome, "reason": "付款分配不完整或超过原费用剩余额，不能靠备注强行核销。",
                "action": "在同一列写清拆分金额，或补调整原费用的真实账单。"}
    for allocation in old:
        allocation["component_id"] = destination["id"]
        allocation["note_id"] = note.id
    n["components"].remove(source)
    n["gaps"] = [g for g in n.get("gaps", []) if g.get("component_id") != source["id"]]
    return {**outcome, "state": "applied_to_preview", "category": category,
        "component_id": destination["id"], "released_component_id": source["id"], "cost_change_cents": -amount,
        "reason": "真实付款已转去核销原费用，同范围待核预留已释放，没有再加一笔成本。",
        "action": "等待新批次公式验算；原账和历史批次仍保留。"}


def apply_notes(db, snapshot, *, persist=True):
    """Return a deterministic new input version and persist review receipts only."""
    # Notes alter only normalized facts and top-level revision metadata. Retain
    # the immutable raw/source archives, but isolate every mutable normalized row.
    result = dict(snapshot)
    result["normalized"] = copy.deepcopy(snapshot.get("normalized", {}))
    publication = store.control(db, "publication", lock=persist)
    revision = publication.revision if publication else 0
    latest = _latest(db)
    resolutions = []
    # Resolve the whole set first. A later note must not overwrite a prior
    # classification or cause an allocation before we discover the conflict.
    contexts, by_cash = {}, defaultdict(set)
    for note in latest.values():
        saved = store.control(db, f"note_context:{note.id}")
        ctx = dict(saved.payload) if saved else {}
        contexts[note.id] = ctx
        if ctx.get("cash_id") and note.note.strip():
            by_cash[ctx["cash_id"]].add(unicodedata.normalize("NFKC",note.note).strip())
    applied = {}
    for note in sorted(latest.values(), key=lambda row: row.id):
        ctx = contexts[note.id]
        identity = ctx.get("cash_id")
        if identity and len(by_cash[identity]) > 1:
            ctx["cross_entry_conflict"] = True
        if identity in applied and note.note.strip():
            outcome = {**applied[identity], "state":"already_matched", "id":f"note:{note.id}",
                       "note_id":note.id, "row_id":note.row_id, "table_key":note.table_key,
                       "note_text":note.note, "note_origin":note.origin, "row_version":note.revision,
                       "cost_change_cents":0, "reason":"同笔流水的相同备注只采用一次。"}
        else:
            outcome = _apply_one(result, note, ctx)
            if identity and outcome["state"]=="applied_to_preview":
                applied[identity] = outcome
        outcome["note_revision"] = revision
        resolutions.append(outcome)
        key = f"note_outcome:{note.id}:" + store.digest(outcome)[:20]
        if persist and store.control(db, key) is None:
            _put_control(db, key, outcome, note.revision)
        if persist:
            _put_control(db, f"note_latest_outcome:{note.id}", outcome, note.revision)
    result.setdefault("normalized", {})["note_resolutions"] = resolutions
    issues = db.scalars(select(UnifiedFinanceControl).where(
        (UnifiedFinanceControl.key.like("feishu_note_active_conflict:%")) |
        (UnifiedFinanceControl.key.like("feishu_note_push:%")))).all()
    pending_sync = []
    for issue in sorted(issues, key=lambda row: row.key):
        value = issue.payload
        is_conflict = issue.key.startswith("feishu_note_active_conflict:") and not value.get("resolved")
        is_unknown = issue.key.startswith("feishu_note_push:") and value.get("state") in {"claimed", "unknown"}
        if not (is_conflict or is_unknown):
            continue
        current_note = latest.get((value.get("table_key"), value.get("row_id")))
        if is_conflict and current_note and value.get("local_note_id") is not None and value.get("local_note_id") != current_note.id:
            continue
        pending_sync.append({"id": "note-sync:" + store.digest(issue.key)[:32],
            "code": "note_concurrent_conflict" if is_conflict else "note_write_unknown",
            "message": "ERP与飞书备注有未解决冲突" if is_conflict else "备注外部写入尚未回读确认",
            "action": "核对并保留两份说明，再确认同一列备注" if is_conflict else "按原记录回读写入结果，不重复写入",
            "blocking": True, "note_issue_version": store.digest(value)})
    result["normalized"].setdefault("gaps", []).extend(pending_sync)
    result["note_revision"] = revision
    attention = len(pending_sync) + sum(r["state"] not in {"applied_to_preview", "already_matched", "withdrawn"} for r in resolutions)
    if persist:
        _put_control(db, "note_processing", {"attention_count": attention, "reviewed_count": len(resolutions),
            "applied_count": sum(r["state"] == "applied_to_preview" for r in resolutions),
            "source_version": result.get("financial_source_version", result.get("source_version")),
            "processor_version": PROCESSOR_VERSION}, revision)
    return result


def _status_controls(db, namespace):
    # These internal keys use a literal lower-case namespace followed by ':'.
    # SQLite LIKE scans unrelated (often very large) archived controls and
    # treats '_' as a wildcard. The binary key index covers [name:, name;).
    key = UnifiedFinanceControl.key
    query = select(UnifiedFinanceControl).where(
        key >= namespace + ":", key < namespace + ";"
    )
    if db.get_bind().dialect.name == "sqlite":
        # Preserve the previous scan order if several conflicts share a row.
        query = query.order_by(literal_column("rowid"))
    return db.scalars(query).all()


def note_statuses(db, table_key):
    latest = _latest(db, table_key)
    rows = _status_controls(db, "note_latest_outcome")
    output = {}
    for row in rows:
        value = row.payload
        note = latest.get((table_key, value.get("row_id")))
        if value.get("table_key") != table_key or note is None or value.get("note_id") != note.id:
            continue
        output[note.row_id] = {"note_state": value["state"], "note_reason": value["reason"],
            "note_action": value["action"], "processed_row_version": value["row_version"]}
    conflicts = _status_controls(db, "feishu_note_active_conflict")
    for row in conflicts:
        value = row.payload
        if value.get("table_key") != table_key or value.get("resolved"):
            continue
        note = latest.get((table_key, value.get("row_id")))
        if note and value.get("local_note_id") is not None and note.id != value.get("local_note_id"):
            continue
        identity_problem = value.get("reason") in _IDENTITY_CONFLICT_REASONS
        output[value["row_id"]] = {"note_state": "conflict",
            "note_reason": "该表的记录关联信息发生变化，原备注已保留。" if identity_problem else "ERP和飞书的备注同时发生修改，两份内容均已保留。",
            "note_action": "核对并恢复这条记录的原关联后自动解除，无需重复填写备注。" if identity_problem else "核对两份说明后，将同一列改成最终一致的备注。",
            "processed_row_version": value.get("local_revision", 0),
            "remote_note": value.get("remote_text"), "local_note": note.note if note else ""}
    unknown = _status_controls(db, "feishu_note_push")
    for row in unknown:
        value = row.payload
        if value.get("table_key") != table_key or value.get("state") not in {"claimed", "unknown"}:
            continue
        note = latest.get((table_key, value.get("row_id")))
        if note and note.id == value.get("note_id"):
            output[note.row_id] = {"note_state": "sync_unknown", "note_reason": "备注写入飞书的结果尚未确认，原记录保留，未重复发送。",
                "note_action": "系统下次按同记录回读核实；无需重填多列。", "processed_row_version": value.get("row_version", 0)}
    return output


def _partition_note_records(client, table, reader):
    """Read every physical owner, retaining logical note identity and old cursors."""
    from app.services.unified_finance_sharding import parts_for
    parts = parts_for(client.state, table)
    owners, logical_owners = {}, {}
    for physical in parts:
        if physical not in client.state.get("tables", {}):
            raise ValueError("note_partition_table_missing:" + physical)
        owned = {}
        for logical, owner in client.state.get("rolling", {}).get(physical, {}).get("rows", {}).items():
            record_id = owner.get("record_id")
            if record_id in owned or logical in logical_owners:
                raise ValueError("duplicate_partition_note_owner:" + table)
            owned[record_id] = (logical, owner)
            logical_owners[logical] = physical
        owners[physical] = owned
    seen_records, seen_identities = set(), set()
    for physical in parts:
        for record in reader(physical):
            remote_identity = (physical, record.get("record_id"))
            if remote_identity in seen_records:
                raise ValueError("duplicate_partition_note_record:" + table)
            seen_records.add(remote_identity)
            identity = scalar(record.get("fields", {}).get("记录编号"))
            if identity:
                if identity in seen_identities:
                    raise ValueError("duplicate_partition_note_identity:" + table)
                seen_identities.add(identity)
            yield physical, owners[physical], record


_IDENTITY_CONFLICT_REASONS = {"owned_remote_identity_changed", "owned_batch_identity_invalid"}


def _identity_conflict_key(table, physical, logical, record_id):
    return "feishu_note_active_conflict:" + store.digest(["identity", table, physical, logical, record_id])[:40]


def pull_feishu_notes(db, client, *, batch_id, remote_batch_id, table_keys=None, records_reader=None):
    """Prefetch bounded GET-only note pages; process all notes on the owner thread."""
    from app.services.unified_finance_sharding import parts_for
    reader=records_reader or client.records
    method=getattr(reader,'__name__',None)
    options=dict(batch_id=batch_id,remote_batch_id=remote_batch_id,table_keys=table_keys)
    if (not isinstance(client,ShadowFeishu) or client.read_concurrency==1
            or getattr(reader,'__self__',None) is not client or method not in ('records','notes_records')):
        return _pull_feishu_notes(db,client,records_reader=reader,**options)
    specs=catalog.get_catalog()
    selected=set(table_keys) if table_keys is not None else set(client.state.get('tables',{}))
    options['table_keys']=selected  # Preserve one-shot selections for the processing pass.
    keys=[]
    manual_mode_ready = bool(client.state.get('order_manual_mode_field_ready'))
    for spec in specs['tables']+specs['support_tables']:
        table=spec['table_key'];parts=parts_for(client.state,table)
        writable = catalog.can_write_note(table) or (table=='calculation_02' and manual_mode_ready)
        if selected.intersection(parts) and writable and spec.get('dataset'):
            keys.extend(parts)
    if len(keys)!=len(set(keys)):
        raise ValueError('duplicate_prefetch_note_table')
    with closing(read_many(client,keys,lambda remote,key:getattr(remote,method)(key))) as reads:
        def observed(physical):
            key,records=next(reads)
            if key!=physical:
                raise ValueError('prefetch_note_table_identity_mismatch')
            return records
        return _pull_feishu_notes(db,client,records_reader=observed,**options)


def _pull_feishu_notes(db, client, *, batch_id, remote_batch_id, table_keys=None, records_reader=None):
    """Read notes with row-version cursors. Never overwrite either editor."""
    from app.services.unified_finance_sharding import parts_for
    remote_batch_id = str(remote_batch_id)
    latest_cache = _latest(db)
    cursor_cache = {r.key: r for r in db.scalars(select(UnifiedFinanceControl).where(
        UnifiedFinanceControl.key.like("feishu_note_cursor:%"))).all()}
    push_cache = {r.key: r for r in db.scalars(select(UnifiedFinanceControl).where(
        UnifiedFinanceControl.key.like("feishu_note_push:%"))).all()}
    identity_conflicts = {r.key: r for r in db.scalars(select(UnifiedFinanceControl).where(
        UnifiedFinanceControl.key.like("feishu_note_active_conflict:%"))).all()
        if r.payload.get("reason") in _IDENTITY_CONFLICT_REASONS}
    specs = catalog.get_catalog()
    specs = specs["tables"] + specs["support_tables"]
    selected = set(table_keys) if table_keys is not None else set(client.state.get("tables", {}))
    report = {"imported": 0, "unchanged": 0, "conflicts": [], "source_missing": [], "retired_checked": 0, "retired_imported": 0, "unowned_ignored": 0}
    manual_mode_ready = bool(client.state.get("order_manual_mode_field_ready"))
    for spec in specs:
        table = spec["table_key"]
        writable = catalog.can_write_note(table) or (table == "calculation_02" and manual_mode_ready)
        if (not selected.intersection(parts_for(client.state, table))
                or not writable or not spec.get("dataset")):
            continue
        dataset = "calculation_02" if table == "calculation_02" else spec["dataset"]
        for physical, owned, record in _partition_note_records(client, table, records_reader or client.records):
            fields = record.get("fields", {})
            identity = str(scalar(fields.get("记录编号")) or "")
            record_batch = str(scalar(fields.get("批次")))
            original_batch_id = batch_id
            retired = record_batch != remote_batch_id
            if "rolling" in client.state:
                binding = owned.get(record.get("record_id"))
                if not binding:
                    report["unowned_ignored"] += 1; continue
                logical, owner = binding
                identity_owner = {"table": table, "physical_table": physical,
                                  "logical_id": logical, "record_id": record.get("record_id")}
                identity_key = _identity_conflict_key(table, physical, logical, record.get("record_id"))
                if record_batch != str(owner.get("record_batch_id",owner.get("batch_id"))) or identity != record_batch + ":" + logical:
                    report["source_missing"].append({"table": table, "row_id": logical, "reason": "owned_remote_identity_changed"})
                    _issue_control(db, identity_key,
                        {"table": table, "table_key": dataset, "row_id": logical.removeprefix(dataset + ":"),
                         "state": "conflict", "reason": "owned_remote_identity_changed", "local_note_id": None,
                         "owner": identity_owner})
                    continue
                if owner.get('record_batch_id') is not None:
                    retired = bool(owner.get('retired'))
                try:
                    original_batch_id = int(owner["batch_id"])
                except (ValueError, TypeError, KeyError):
                    report["source_missing"].append({"table": table, "row_id": logical, "reason": "owned_batch_identity_invalid"})
                    _issue_control(db, identity_key,
                        {"table": table, "table_key": dataset, "row_id": logical.removeprefix(dataset + ":"),
                         "state": "conflict", "reason": "owned_batch_identity_invalid", "local_note_id": None,
                         "owner": identity_owner})
                    continue
            elif retired:
                continue
            prefix = (record_batch + ":") if table == "calculation_02" else (record_batch + ":" + dataset + ":")
            if not identity.startswith(prefix):
                continue
            row_id = identity[len(prefix):]
            if "rolling" in client.state:
                # A restored exact owner resolves only an identity conflict,
                # even if the human text stayed unchanged. Earlier releases
                # used either (dataset,row) or (table,logical) keys. Retire a
                # legacy marker only for its own table, never a healthy mirror.
                keys = {"feishu_note_active_conflict:" + store.digest(value)[:40]
                        for value in ([dataset, row_id], [table, logical])}
                keys.add(identity_key)
                for key in keys:
                    conflict = identity_conflicts.get(key)
                    if (conflict and not conflict.payload.get("resolved")
                            and conflict.payload.get("table") == table
                            and conflict.payload.get("owner", identity_owner) == identity_owner):
                        _issue_control(db, key, {**conflict.payload, "resolved": True}, conflict.revision)
            if retired:
                report["retired_checked"] += 1
            human_col = "人工指定模式" if table == "calculation_02" else "你的备注"
            text = scalar(fields.get(human_col)) or ""
            if not isinstance(text, str):
                report["conflicts"].append({"table": table, "row_id": row_id, "reason": "invalid_note_type"}); continue
            text = text.strip()
            # Part 1 keeps its original physical key, so its existing cursor is
            # unchanged. Equal record IDs in different parts cannot collide.
            cursor_key = "feishu_note_cursor:" + store.digest([physical, record.get("record_id") or identity])[:40]
            cursor = cursor_cache.get(cursor_key)
            latest = latest_cache.get((dataset, row_id))
            current_revision = latest.revision if latest else 0
            push_key = "feishu_note_push:" + store.digest([physical, record.get("record_id") or identity])[:40]
            uncertain = push_cache.get(push_key)
            if uncertain and uncertain.payload.get("state") in {"claimed", "unknown"} and text == uncertain.payload.get("after"):
                _issue_control(db, push_key, {**uncertain.payload, "state": "confirmed"}, uncertain.revision)
                cursor_cache[cursor_key] = cursor = _put_control(db, cursor_key, {"text": text,
                    "row_version": uncertain.payload["row_version"], "note_id": uncertain.payload["note_id"]})
            if cursor and cursor.payload.get("text") == text:
                report["unchanged"] += 1; continue
            if latest and latest.note == text:
                cursor_cache[cursor_key] = _put_control(db, cursor_key, {"text": text, "row_version": latest.revision, "note_id": latest.id})
                active = store.control(db, "feishu_note_active_conflict:" + store.digest([dataset, row_id])[:40])
                if active and active.payload.get("reason") not in _IDENTITY_CONFLICT_REASONS:
                    _issue_control(db, active.key, {**active.payload, "resolved": True}, latest.revision)
                report["unchanged"] += 1; continue
            if not cursor and not text:
                if latest:
                    cursor_cache[cursor_key] = _put_control(db, cursor_key, {"text": "", "row_version": 0})
                report["unchanged"] += 1; continue
            expected = cursor.payload.get("row_version", 0) if cursor else (current_revision if latest and latest.note == text else 0)
            try:
                note = save_note(db, batch_id=original_batch_id, table_key=dataset, row_id=row_id, note=text,
                    expected_revision=expected, author="feishu_user", origin="feishu")
            except ValueError as exc:
                conflict = {"table": table, "table_key": dataset, "row_id": row_id, "state": "conflict",
                    "reason": str(exc), "remote_text": text, "local_note_id": latest.id if latest else None,
                    "local_revision": current_revision, "remote_base_revision": expected}
                key = "feishu_note_conflict:" + store.digest(conflict)[:40]
                _put_control(db, key, conflict, current_revision)
                _issue_control(db, "feishu_note_active_conflict:" + store.digest([dataset, row_id])[:40], conflict, current_revision)
                if str(exc) == "note_source_record_missing":
                    report["source_missing"].append({"table": table, "row_id": row_id, "batch_id": original_batch_id, "reason": str(exc)})
                report["conflicts"].append({k: v for k, v in conflict.items() if k != "remote_text"})
                continue
            cursor_cache[cursor_key] = _put_control(db, cursor_key, {"text": text, "row_version": note.revision, "note_id": note.id})
            latest_cache[(dataset, row_id)] = note
            active = store.control(db, "feishu_note_active_conflict:" + store.digest([dataset, row_id])[:40])
            if active and active.payload.get("reason") not in _IDENTITY_CONFLICT_REASONS:
                _issue_control(db, active.key, {**active.payload, "resolved": True}, note.revision)
            report["imported"] += 1
            if retired:
                report["retired_imported"] += 1
    return report


def push_feishu_notes(db, client, *, batch_id, remote_batch_id, checkpoint_db=None, table_keys=None):
    """Compatibility no-op: the human note column is permanently pull-only.

    Feishu has no conditional record update for this column. A read-before-write
    cannot prevent a human edit between GET and POST, so no outbound note write
    is implemented. ERP notes belong in the program-owned read-only result text.
    Historical uncertain writes are recovered by pull_feishu_notes readback.
    """
    return {"state": "disabled_human_note_column_read_only", "pushed": 0,
            "unchanged": 0, "unknown": [], "conflicts": []}
