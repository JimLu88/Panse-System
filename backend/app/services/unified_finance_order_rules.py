"""Unified 5-mode order cost rules, parameter table (foundation_19), and Feishu formulas (calculation_02).

Collapses legacy scattered order cost heuristics into 5 transparent formula modes
driven by raw imported order facts + a visible parameter table (foundation_19) +
a single manual override column (人工指定模式) on calculation_02:
  1. 常规五分项        — Standard 5-part sum (settled actual replaces estimate; parts guarded)
  2. 样块固定套餐 / 插座固定套餐 — Small-item fixed unit + packing/freight from parameter table
  3. 片段比例85% / 定制兜底85% / 纯材料比例80% — Net-receipt percentage cap, floor, or direct ratio
  4. 纯实账直取        — Sum of verified/recorded actuals only, without whole-furniture estimates
  5. 免商品本体 / 退货入库仅留实损 — Zero product body cost (main-order addon, non-product, unproduced refund)
"""
from __future__ import annotations

from copy import deepcopy
from decimal import Decimal, ROUND_HALF_UP
import re
from types import SimpleNamespace
from typing import Any

from app.services.unified_finance_feishu import field
from app.services.unified_finance_pricing import money_cents, positive_quantity

PARAM_TABLE = "foundation_19"
ORDER_CALC_TABLE = "calculation_02"
RULE_VERSION = "order-rules-5mode-20261206-v1"

VALID_MODES = (
    "常规五分项",
    "样块固定套餐",
    "插座固定套餐",
    "片段比例85%",
    "定制兜底85%",
    "纯材料比例80%",
    "纯实账直取",
    "免商品本体",
    "退货入库仅留实损",
)

PARAM_NUMERIC_FIELDS = (
    "样块单块木作分",
    "样块每单打包分",
    "样块每单运费分",
    "样块除数分",
    "样块实付上限分",
    "插座单价分",
    "插座每单运费分",
    "片段与定制比例百分数",
    "纯材料比例百分数",
    "小额片段阈值分",
    "片段成本占比百分数",
    "定制兜底起算分",
    "榉木运费我方比例百分数",
    "本批榉木运费原总额分",
    "本批榉木运费我方合计分",
)

ORDER_RULE_TEXT_FIELDS = (
    "参数集",
    "系统识别模式",
    "人工指定模式",
)

# Compact operand set on calculation_02 (keeps total columns well within 100-field budget
# across multiple sharded formula generations). Settled actuals use -1 when absent and >=0 in fen.
ORDER_RULE_NUMERIC_FIELDS = (
    "允许人工模式",
    "插座个数",
    "原预估木作分",
    "原预估配件分",
    "原预估打包分",
    "原预估物流分",
    "原预估安装分",
    "原整单预估分",
    "实账木作分",
    "实账配件分",
    "实账打包分",
    "实账物流分",
    "实账安装分",
)

SAMPLE_KEYWORDS = ("样块", "小样", "样品")
BARTER_MARKER = "【已核实博主置换·计入订单】"
REFUND_KEEP_COST_MARKERS = ("【已确认退款保留成本】", "订单全额退款但成本已发生")
_CLONE_SKU_SUFFIX_RE = re.compile(r"[A-Za-z]\d+\s*$")
_FURNITURE_DIMENSION_RE = re.compile(r"\d+(?:\.\d+)?\s*(?:米|m|cm|厘米|mm)(?![A-Za-z])", re.IGNORECASE)
_PURE_SOCKET_MAX_IMPLICIT_GROSS_CENTS = 50000
_PURE_SOCKET_MAX_UNIT_GROSS_CENTS = 15000


def is_custom_order_sku(sku_code: str | None, product_code: str | None = None) -> bool:
    """Detect custom SKU code (>=90 or -改), including Taobao cloned-link suffixes like B1/B2."""
    from app.services import sku_utils
    if sku_utils.is_custom_sku_code(sku_code, product_code):
        return True
    if not sku_code:
        return False
    raw = str(sku_code).strip()
    stripped = _CLONE_SKU_SUFFIX_RE.sub("", raw)
    return stripped != raw and sku_utils.is_custom_sku_code(stripped, product_code)


def resolve_pure_socket_package_qty(full_note: str, gross_cents: int | None) -> int | None:
    """Return socket quantity for pure 100-yuan-multiple socket addon orders, or None if mixed/furniture.

    Guards against high-value custom furniture orders (e.g. 5,100 CNY with '1.7米长...再加个插座')
    being divided by 100 into 51 sockets.
    """
    if not (gross_cents and gross_cents > 0 and gross_cents % 10000 == 0):
        return None
    from app.services.custom_order_reconcile_service import is_pure_socket_addon, socket_qty_explicit
    if not is_pure_socket_addon(full_note) or _FURNITURE_DIMENSION_RE.search(full_note):
        return None
    explicit_qty = socket_qty_explicit(full_note)
    if explicit_qty is not None:
        return explicit_qty if gross_cents <= explicit_qty * _PURE_SOCKET_MAX_UNIT_GROSS_CENTS else None
    if gross_cents <= _PURE_SOCKET_MAX_IMPLICIT_GROSS_CENTS:
        return max(1, gross_cents // 10000)
    return None


def non_product_service_reason(order: dict[str, Any]) -> str | None:
    """Return zero-cost reason for pure service/postage/dedicated links, without zeroing multi-item furniture.

    Taobao concatenates bundled '商家安装 商家安装' or '送货入户' onto the main product_name with commas;
    when at least one comma-separated title is real furniture and the SKU itself is not a service/dedicated SKU,
    the order must retain its furniture cost.
    """
    if order.get("is_refill"):
        return "补单(刷单)无真实生产成本, 成本在补单记录核算"
    from app.services.order_cost_service import _OFFICIAL_SERVICE_KW, zero_cost_reason
    sku = str(order.get("sku") or "").strip()
    sku_code = str(order.get("sku_code") or "").strip()
    pname = str(order.get("product_name") or "").strip()
    sub_titles = [p.strip() for p in pname.split(",") if p.strip()]
    has_furniture_title = any(not any(k in p for k in _OFFICIAL_SERVICE_KW) for p in sub_titles)
    sku_is_service = any(k in f"{sku} {sku_code}" for k in _OFFICIAL_SERVICE_KW) or sku_code == "PPS0000000800000"
    if len(sub_titles) > 1 and has_furniture_title and not sku_is_service:
        return None
    return zero_cost_reason(
        SimpleNamespace(
            is_refill=False,
            sku=order.get("sku"),
            sku_code=order.get("sku_code"),
            product_name=order.get("product_name"),
        )
    )


def half_up_cents(numerator: int, denominator: int) -> int:
    q, r = divmod(abs(int(numerator)), int(denominator))
    ans = q + int(r * 2 >= int(denominator))
    return ans if numerator >= 0 else -ans


def load_rule_parameters(settings: dict[str, Any] | None = None) -> dict[str, int]:
    """Build exact integer-fen rule parameters from settings with safe defaults."""
    s = settings or {}

    def pos_cents(key: str, default_yuan: str) -> int:
        raw = str(s.get(key) or "").strip()
        try:
            val = money_cents(raw) if raw else None
        except ValueError:
            val = None
        return val if (val is not None and val > 0) else money_cents(default_yuan)

    def pct_int(key: str, default_pct: int) -> int:
        raw = str(s.get(key) or "").strip()
        if raw:
            try:
                val = int(Decimal(raw).quantize(Decimal(1), rounding=ROUND_HALF_UP))
                if 0 <= val <= 100:
                    return val
            except Exception:
                pass
        return default_pct

    return {
        "样块单块木作分": pos_cents("fin_sample_wood_unit", "6"),
        "样块每单打包分": pos_cents("fin_sample_packing", "2"),
        "样块每单运费分": pos_cents("fin_sample_freight", "5"),
        "样块除数分": pos_cents("fin_sample_paid_divisor", "21"),
        "样块实付上限分": pos_cents("fin_sample_max_paid", "200"),
        "插座单价分": 5500,
        "插座每单运费分": 800,
        "片段与定制比例百分数": 85,
        "纯材料比例百分数": 80,
        "小额片段阈值分": 50000,
        "片段成本占比百分数": 50,
        "定制兜底起算分": 150000,
        "榉木运费我方比例百分数": pct_int("fin_beech_freight_our_pct", 30),
        "本批榉木运费原总额分": 0,
        "本批榉木运费我方合计分": 0,
    }


BEECH_FACTORY_COUNTERPARTIES = frozenset({"**男", "*伟男", "程卫燕(**男)", "伟男(**男)", "简爱(**男)"})
BEECH_FREIGHT_KEYWORDS = ("运费", "叉车", "搬运", "材料到货")


def is_beech_wood_freight_flow(row: dict[str, Any]) -> bool:
    """Identify factory beech-wood arrival/forklift freight flows subject to 30/70 split."""
    cp = str(row.get("counterparty") or "").strip()
    recon = str(row.get("reconciliation_type") or "").strip()
    rmk = str(row.get("remark") or "").strip()
    if not rmk or "榉木" not in rmk or "样块" in rmk:
        return False
    if not any(kw in rmk for kw in BEECH_FREIGHT_KEYWORDS):
        return False
    return recon == "factory_payment" or cp in BEECH_FACTORY_COUNTERPARTIES


def _all_notes(order: dict[str, Any]) -> str:
    return " ".join(
        str(order.get(k) or "")
        for k in ("remark", "seller_memo", "buyer_message")
    ).strip()


def _seller_notes(order: dict[str, Any]) -> str:
    return " ".join(str(order.get(k) or "") for k in ("remark", "seller_memo")).strip()


def is_sample_order(order: dict[str, Any], gross_cents: int | None, params: dict[str, int]) -> bool:
    name = str(order.get("product_name") or "")
    if not any(kw in name for kw in SAMPLE_KEYWORDS):
        return False
    if gross_cents is not None and gross_cents > params["样块实付上限分"]:
        return False
    return True


def sample_blocks(gross_cents: int | None, qty: int | None, params: dict[str, int]) -> int:
    if gross_cents is not None and gross_cents > 0:
        return max(1, half_up_cents(gross_cents, params["样块除数分"]))
    return max(1, int(qty or 1))


def detect_primary_order_transfer(order: dict[str, Any], oid: str, all_orders: dict[str, dict[str, Any]]) -> str | None:
    """Return primary order_no if this order is a confirmed addon/re-order whose cost belongs to another main order."""
    seller_note = _seller_notes(order)
    full_note = _all_notes(order)

    # 1. Explicit re-order / voided replacement ("重拍为订单 XXX" / "重下新单 XXX" / "旧订单取消，换成现在")
    reorder_match = re.search(
        r"(?:重拍为(?:订单)?|重下新单|退款重拍成本归属.*?(?:→|->)\s*重拍单)\s*(\d{12,30})",
        seller_note,
    )
    if reorder_match:
        target = reorder_match.group(1)
        if target != oid and target in all_orders:
            return target

    # 2. Explicit cost-on-primary-order note (guarding against receiving main order repeating donor note)
    incoming_match = re.search(
        r"(?:补差价订单|原退单|原单)\s*(\d{12,30}).*?(?:归|归入|→|->)\s*(?:新|重拍|原)?(?:主订单|主单|重拍单)?\s*(\d{12,30})",
        seller_note,
    )
    if incoming_match and incoming_match.group(2) == oid and incoming_match.group(1) != oid:
        return None

    parent_match = re.search(
        r"(?:成本(?:归|计入|已含在)|材料成本归|全部成本账单归入)(?:新|重拍|原)?(?:主订单|主单)\s*(\d{12,30})",
        seller_note,
    )
    if parent_match:
        target = parent_match.group(1)
        if target != oid and target in all_orders:
            return target

    # 3. Pre-extracted non-PII same-customer bigger main order or Taobao buyer-ID suffix match for "追加" addons
    if "追加" in full_note and "追加小配件" not in seller_note:
        from app.services.custom_order_reconcile_service import is_pure_socket_addon
        if not is_pure_socket_addon(full_note):
            prelinked = str(order.get("bigger_main_order_no") or "")
            if prelinked and prelinked != oid and prelinked in all_orders:
                return prelinked
            # Taobao order_no embeds a stable 6-digit buyer hash at the tail of 18/19-digit order numbers
            if re.fullmatch(r"\d{18,19}", oid):
                suffix = oid[-6:]
                my_paid = money_cents(order.get("paid_amount")) or 0
                candidates = [
                    other_id for other_id, other in all_orders.items()
                    if other_id != oid
                    and re.fullmatch(r"\d{18,19}", other_id)
                    and other_id[-6:] == suffix
                    and not other.get("is_refill")
                    and other.get("status") in {"paid", "shipped", "signed", "completed", "success", "finished", "aftersales"}
                    and (money_cents(other.get("paid_amount")) or 0) > max(my_paid, 100000)
                ]
                if candidates:
                    return sorted(candidates)[0]
    return None


def compute_mode_cost_cents(mode: str, operands: dict[str, Any], params: dict[str, int]) -> int | None:
    """Pure integer-fen evaluator identical to the Feishu formula on calculation_02."""
    if not operands.get("商品规则已知", 1):
        # Unknown receipt still preserves standard 5-part estimate if mode is standard
        if mode != "常规五分项":
            return None
    gross = int(operands.get("原实付输入分") or 0)
    refund = int(operands.get("原退款输入分") or 0)
    net_paid = max(0, gross - refund)

    base_parts_sum = sum(
        int(operands[f"实账{c}分"]) if operands.get(f"有{c}实账") else int(operands[f"原预估{c}分"])
        for c in ("木作", "配件", "打包", "物流", "安装")
    )
    if operands.get("五分项预估齐全"):
        standard_cost = base_parts_sum
    else:
        standard_cost = max(int(operands.get("原整单预估分") or 0), base_parts_sum)

    if mode == "免商品本体":
        return 0
    if mode == "退货入库仅留实损":
        return (
            int(operands.get("实账打包分") or 0)
            + int(operands.get("实账物流分") or 0)
            + int(operands.get("实账安装分") or 0)
        )
    if mode == "样块固定套餐":
        blocks = sample_blocks(gross, operands.get("订单件数", 1), params)
        return (
            params["样块单块木作分"] * blocks
            + params["样块每单打包分"]
            + params["样块每单运费分"]
        )
    if mode == "插座固定套餐":
        qty = max(1, int(operands.get("插座个数") or 1))
        return params["插座单价分"] * qty + params["插座每单运费分"]
    if mode == "纯实账直取":
        return sum(
            int(operands.get(f"实账{c}分") or 0)
            for c in ("木作", "配件", "打包", "物流", "安装")
        )
    if mode == "纯材料比例80%":
        return half_up_cents(net_paid * params["纯材料比例百分数"], 100)
    if mode == "片段比例85%":
        return half_up_cents(net_paid * params["片段与定制比例百分数"], 100)
    if mode == "定制兜底85%":
        floor_val = half_up_cents(net_paid * params["片段与定制比例百分数"], 100)
        return max(standard_cost, floor_val)
    return standard_cost


def warning_label(effective_mode: str, operands: dict[str, Any], params: dict[str, int]) -> str:
    if not operands.get("实收已知", 1):
        return "缺实收金额待补"
    gross = int(operands.get("原实付输入分") or 0)
    refund = int(operands.get("原退款输入分") or 0)
    if refund > gross:
        return "退款大于实付待核"
    net_paid = max(0, gross - refund)
    base_cost = compute_mode_cost_cents("常规五分项", operands, params) or 0
    if (
        effective_mode == "常规五分项"
        and not operands.get("有木作实账")
        and net_paid > params["小额片段阈值分"]
        and net_paid < base_cost
        and net_paid * 100 >= base_cost * params["片段成本占比百分数"]
    ):
        return "疑似打折亏损单待核"
    return ""


def classify_system_mode(
    order: dict[str, Any],
    oid: str,
    *,
    gross_cents: int | None,
    refund_cents: int | None,
    is_returned_inbound: bool,
    has_wood_bill: bool,
    has_verified_parts_only_fragment: bool,
    standard_cost_cents: int,
    wood_est_cents: int | None,
    is_custom: bool,
    skip_custom_floor: bool,
    override_meta: dict[str, Any],
    all_orders: dict[str, dict[str, Any]],
    params: dict[str, int],
) -> tuple[str, int, str]:
    """Deterministic P1 -> P5 priority waterfall returning (mode, socket_qty, reason)."""
    seller_note = _seller_notes(order)
    full_note = _all_notes(order)
    net_paid = None if gross_cents is None else max(0, gross_cents - (refund_cents or 0))

    # --- P1: 免商品本体 / 退货入库仅留实损 ---
    if is_returned_inbound and gross_cents is not None and (refund_cents or 0) >= gross_cents:
        return "退货入库仅留实损", 0, "确认退货入库：商品收回不计损，仅计实际打包物流安装"

    if any(tok in seller_note for tok in ("客户失联", "不生产", "未生产且不发货")) and (money_cents(order.get("theoretical_cost")) == 0):
        return "免商品本体", 0, "人工确认未生产不发货，商品成本为0"

    primary_no = detect_primary_order_transfer(order, oid, all_orders)
    if primary_no and not has_wood_bill and not (
        override_meta.get("socket_addon_confirmed") or override_meta.get("confirmed_socket_qty")
    ):
        if not ("仅追加1个插座" in seller_note and "插座成本55元" in seller_note):
            return "免商品本体", 0, f"补差/重拍单成本归主订单 {primary_no}"

    # Full refund (>=99% of gross) without explicit keep-cost / started-custom-production marker
    if (
        gross_cents is not None
        and gross_cents > 0
        and refund_cents is not None
        and refund_cents * 100 >= gross_cents * 99
        and not any(m in seller_note for m in (BARTER_MARKER, *REFUND_KEEP_COST_MARKERS))
    ):
        # Preserve explicit started-production generic custom test/business contract unless factory offset noted
        is_generic_started = (
            str(order.get("sku") or "").strip() in {"大件家具定制", "小件家具定制"}
            and "开始制作" in full_note
            and "抵消" not in seller_note
        )
        if not is_generic_started:
            if "退货退款" in seller_note or any(
                (money_cents(order.get(f)) or 0) > 0
                for f in ("actual_packing", "actual_logistics", "actual_install")
            ):
                if has_wood_bill and "抵消" not in seller_note:
                    return "纯实账直取", 0, "全额退款但已有核实工厂及履约实账"
                return "退货入库仅留实损", 0, "全额退款：免除未发生商品预估，仅保留已发生打包物流安装实损"
            return "免商品本体", 0, "全额退款未发生实际生产损耗，免除整件预估"

    # Non-product link check (official service / postage / dedicated link, excluding multi-item furniture)
    non_prod_reason = non_product_service_reason(order)

    # --- P2: 小件固定套餐 (样块 / 插座) — MUST precede <=500 fragment rule ---
    if is_sample_order(order, gross_cents, params):
        return "样块固定套餐", 0, "样块固定套餐：按参数表 6元/块+2元打包+5元运费"

    if override_meta.get("socket_addon_confirmed") or override_meta.get("confirmed_socket_qty"):
        sq = positive_quantity(override_meta.get("socket_qty") or override_meta.get("confirmed_socket_qty")) or 1
        unit = money_cents(override_meta.get("parts_unit_cost") or override_meta.get("confirmed_socket_unit_cost"))
        fr = money_cents(override_meta.get("confirmed_socket_freight") or override_meta.get("freight_per_order"))
        if (unit in (None, params["插座单价分"])) and (fr in (None, params["插座每单运费分"])):
            return "插座固定套餐", sq, f"确认插座套餐：{sq}个×55元+运费8元"

    if "仅追加1个插座" in seller_note and "插座成本55元" in seller_note and "快递8元" in seller_note:
        return "插座固定套餐", 1, "人工确认混合补差仅追加1个插座(55元+8元运费)"

    from app.services.custom_order_reconcile_service import is_pure_socket_addon, socket_qty_explicit
    pure_sq = resolve_pure_socket_package_qty(full_note, gross_cents)
    if pure_sq is not None:
        return "插座固定套餐", pure_sq, f"纯插座追加：{pure_sq}个×55元+运费8元"

    if non_prod_reason:
        if has_wood_bill or (money_cents(order.get("actual_cost")) or 0) > 0:
            return "纯实账直取", 0, "专链/补拍但有真实工厂木作账单，按纯实账直取"
        if is_custom and is_pure_socket_addon(full_note):
            sq = socket_qty_explicit(full_note) or 1
            return "插座固定套餐", sq, "专链补拍纯插座"
        return "免商品本体", 0, f"非产品专链归零：{non_prod_reason}"

    # --- P3: 纯实账直取 (片段实配件) ---
    if has_verified_parts_only_fragment:
        return "纯实账直取", 0, "无工厂木作账单且实付低于木作预估，按已确认实配件及实际履约直取"

    # --- P4: 净实收比例计价 (80% / 85% 片段封顶 / 85% 定制兜底) ---
    if "纯增加材料费用" in seller_note and "80%" in seller_note and not has_wood_bill:
        return "纯材料比例80%", 0, "人工确认纯增加材料费用按净实收80%核算"

    if "追加小配件" in seller_note and "85%" in seller_note:
        return "片段比例85%", 0, "人工确认追加小配件按净实收85%核算"

    if (
        net_paid is not None
        and net_paid > 0
        and not has_wood_bill
        and standard_cost_cents > 0
        and (
            (net_paid <= params["小额片段阈值分"] and net_paid < standard_cost_cents)
            or (net_paid * 100 < standard_cost_cents * params["片段成本占比百分数"])
        )
    ):
        return "片段比例85%", 0, "无工厂账单且净实收低于整件预估50%(或≤500元)，按差价/微定制片段85%核算"

    if (
        is_custom
        and not skip_custom_floor
        and net_paid is not None
        and net_paid >= params["定制兜底起算分"]
        and standard_cost_cents < half_up_cents(net_paid * params["片段与定制比例百分数"], 100)
    ):
        return "定制兜底85%", 0, "定制大单总成本低于净实收85%，按85%兜底防漏配件"

    # --- P5: 常规五分项 ---
    return "常规五分项", 0, "常规五分项逐项计价（已结清实账替换对应预估）"


def install_order_rule_inputs(calc) -> None:
    existing_params = calc.prepare_fields(PARAM_TABLE)
    for spec in [field("参数集"), field("规则版本")] + [field(n, 2, formatter="0") for n in PARAM_NUMERIC_FIELDS]:
        if spec["field_name"] not in existing_params:
            calc.ensure_input_field(PARAM_TABLE, spec)

    existing_orders = calc.prepare_fields(ORDER_CALC_TABLE)
    specs = (
        [field(n) for n in ORDER_RULE_TEXT_FIELDS]
        + [field(n, 2, formatter="0") for n in ORDER_RULE_NUMERIC_FIELDS]
    )
    for spec in specs:
        if spec["field_name"] not in existing_orders:
            calc.ensure_input_field(ORDER_CALC_TABLE, spec)
    if isinstance(getattr(calc.client, "state", None), dict):
        calc.client.state["order_manual_mode_field_ready"] = True


def install_order_rule_formulas(calc) -> None:
    """Install 100% transparent Feishu formulas on calculation_02 referencing foundation_19."""
    install_order_rule_inputs(calc)
    calc.formula(
        PARAM_TABLE,
        "榉木运费工厂比例百分数",
        f'100-{calc.ref(PARAM_TABLE, "榉木运费我方比例百分数")}',
    )
    key = ORDER_CALC_TABLE
    r = lambda name: calc.ref(key, name)
    p_matches = [("批次", "批次"), ("参数集", "参数集")]
    param = lambda col: calc.filtered(PARAM_TABLE, col, key, p_matches)

    valid_override = "OR(" + ",".join(f'{r("人工指定模式")}="{m}"' for m in VALID_MODES) + ")"
    mode = calc.formula(
        key,
        "生效计价模式",
        f'IF(AND({r("允许人工模式")}=1,{valid_override}),{r("人工指定模式")},{r("系统识别模式")})',
    )
    gross_ref = r("原收入分")
    refund_ref = r("退款分")
    net_paid = f'MAX(0,{gross_ref}-{refund_ref})'
    five_sum = (
        f'(IF({r("实账木作分")}>=0,{r("实账木作分")},{r("原预估木作分")})'
        f'+IF({r("实账配件分")}>=0,{r("实账配件分")},{r("原预估配件分")})'
        f'+IF({r("实账打包分")}>=0,{r("实账打包分")},{r("原预估打包分")})'
        f'+IF({r("实账物流分")}>=0,{r("实账物流分")},{r("原预估物流分")})'
        f'+IF({r("实账安装分")}>=0,{r("实账安装分")},{r("原预估安装分")}))'
    )
    std_cost = calc.formula(
        key,
        "常规基准商品分",
        f'MAX({r("原整单预估分")},{five_sum})',
    )

    # Mode formulas reading parameters live from foundation_19
    s_div = param("样块除数分")
    s_blocks = f'MAX(1,INT(({gross_ref}+INT({s_div}/2))/MAX(1,{s_div})))'
    sample_expr = f'({param("样块单块木作分")}*{s_blocks}+{param("样块每单打包分")}+{param("样块每单运费分")})'
    socket_expr = f'({param("插座单价分")}*MAX(1,{r("插座个数")})+{param("插座每单运费分")})'
    ratio85_expr = f'INT(({net_paid}*{param("片段与定制比例百分数")}+50)/100)'
    ratio80_expr = f'INT(({net_paid}*{param("纯材料比例百分数")}+50)/100)'
    floor85_expr = f'MAX({std_cost},{ratio85_expr})'
    pure_actual_expr = (
        f'(MAX(0,{r("实账木作分")})+MAX(0,{r("实账配件分")})+MAX(0,{r("实账打包分")})'
        f'+MAX(0,{r("实账物流分")})+MAX(0,{r("实账安装分")}))'
    )
    returned_expr = f'(MAX(0,{r("实账打包分")})+MAX(0,{r("实账物流分")})+MAX(0,{r("实账安装分")}))'

    calc.formula(
        key,
        "规则核算商品分",
        f'IF({mode}="免商品本体",0,'
        f'IF({mode}="退货入库仅留实损",{returned_expr},'
        f'IF({mode}="样块固定套餐",{sample_expr},'
        f'IF({mode}="插座固定套餐",{socket_expr},'
        f'IF({mode}="纯实账直取",{pure_actual_expr},'
        f'IF({mode}="纯材料比例80%",{ratio80_expr},'
        f'IF({mode}="片段比例85%",{ratio85_expr},'
        f'IF({mode}="定制兜底85%",{floor85_expr},{std_cost}))))))))',
    )
    calc.formula(
        key,
        "异常核查提示",
        f'IF(AND(NOT({r("人工指定模式")}=""),NOT({valid_override})),"人工指定模式无效待核",'
        f'IF(AND(NOT({r("人工指定模式")}=""),{r("允许人工模式")}=0),"价格变动原指定模式待重审",'
        f'IF({r("原收入依据已知")}=0,"缺实收金额待补",'
        f'IF({refund_ref}>{gross_ref},"退款大于实付待核",'
        f'IF(AND({mode}="常规五分项",{r("实账木作分")}<0,'
        f'{net_paid}>{param("小额片段阈值分")},{net_paid}<{std_cost},'
        f'{net_paid}*100>={std_cost}*{param("片段成本占比百分数")}),"疑似打折亏损单待核","")))))',
    )


def build_order_rule_rows(calc, result: dict[str, Any], snapshot: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    norm = snapshot.get("normalized") if isinstance(snapshot, dict) else {}
    norm = norm if isinstance(norm, dict) else {}
    params = dict(norm.get("order_rule_parameters") or load_rule_parameters())
    beech_summary = norm.get("beech_freight_summary") or {}
    params.setdefault("榉木运费我方比例百分数", 30)
    params["本批榉木运费原总额分"] = int(beech_summary.get("total_cents") or 0)
    params["本批榉木运费我方合计分"] = int(beech_summary.get("our_cents") or 0)
    param_row = {
        **calc.base_row({"id": "rule-params", "order_no": "计价规则参数字典", "category": "计价参数"}),
        "参数集": "default",
        "规则版本": RULE_VERSION,
        **{k: int(params.get(k, 0)) for k in PARAM_NUMERIC_FIELDS},
    }

    ledger_by_order = {
        str(r["order_id"]): deepcopy(r)
        for r in norm.get("order_rule_rows", [])
        if isinstance(r, dict) and r.get("order_id")
    }
    comp_by_order: dict[str, list[dict[str, Any]]] = {}
    for c in result.get("datasets", {}).get("components", []):
        if c.get("order_id") and c.get("category") not in {"platform", "tax", "aftersales"}:
            comp_by_order.setdefault(str(c["order_id"]), []).append(c)

    cat_map = {
        "wood": "木作",
        "parts": "配件",
        "packing": "打包",
        "logistics": "物流",
        "install": "安装",
    }
    order_additions = []
    expected_orders = {}
    for item in result.get("datasets", {}).get("orders", []):
        oid = str(item["id"])
        rec_id = f"{calc.batch}:{oid}"
        rule_info = ledger_by_order.get(oid)
        if rule_info:
            operands = dict(rule_info["operands"])
            operands.setdefault("允许人工模式", int(rule_info.get("allow_manual_mode", 1)))
            eff_mode = rule_info["effective_mode"]
            # Synchronize post-snapshot procurement/inventory actual replacements in standard mode
            if eff_mode == "常规五分项" and operands.get("五分项预估齐全"):
                by_cat = {c["category"]: c for c in comp_by_order.get(oid, [])}
                extra_adj = sum(
                    int(c.get("cost_cents") or 0)
                    for c in comp_by_order.get(oid, [])
                    if c.get("category") not in cat_map
                )
                for eng_cat, cn_cat in cat_map.items():
                    comp = by_cat.get(eng_cat)
                    if comp and comp.get("cost_cents") is not None:
                        c_val = int(comp["cost_cents"])
                        if comp.get("all_confirmed") or c_val != int(operands.get(f"原预估{cn_cat}分") or 0):
                            operands[f"有{cn_cat}实账"] = 1
                            operands[f"实账{cn_cat}分"] = c_val
                if extra_adj > 0:
                    operands["五分项预估齐全"] = 0
                    base_five = sum(
                        int(operands[f"实账{c}分"]) if operands.get(f"有{c}实账") else int(operands[f"原预估{c}分"])
                        for c in ("木作", "配件", "打包", "物流", "安装")
                    )
                    operands["原整单预估分"] = base_five + extra_adj

            operands["原实付输入分"] = item.get("gross_cents") or 0
            operands["原退款输入分"] = item.get("refund_cents") or 0
            operands["商品规则已知"] = int(item.get("gross_cents") is not None)
            std_val = compute_mode_cost_cents("常规五分项", operands, params)
            final_val = compute_mode_cost_cents(eff_mode, operands, params)
            if item.get("gross_cents") is None:
                final_val = None
            detail_parts = [str(rule_info.get("product_label") or "").strip(), str(rule_info.get("reason") or "").strip()]
            compact_ops = {
                "允许人工模式": int(operands.get("允许人工模式", 1)),
                "插座个数": int(operands.get("插座个数") or 0),
                "原整单预估分": 0 if operands.get("五分项预估齐全") else int(operands.get("原整单预估分") or 0),
            }
            for cn_cat in ("木作", "配件", "打包", "物流", "安装"):
                compact_ops[f"原预估{cn_cat}分"] = int(operands.get(f"原预估{cn_cat}分") or 0)
                compact_ops[f"实账{cn_cat}分"] = int(operands[f"实账{cn_cat}分"]) if operands.get(f"有{cn_cat}实账") else -1
            row = {
                "记录编号": rec_id,
                "参数集": "default",
                "系统识别模式": str(rule_info["system_mode"]),
                "人工指定模式": str(rule_info.get("feishu_manual_mode") or ""),
                "详情": "｜".join(p for p in detail_parts if p),
                **compact_ops,
            }
        else:
            gross = item.get("gross_cents")
            known = gross is not None
            phys_cost = sum(int(c.get("cost_cents") or 0) for c in comp_by_order.get(oid, []))
            compact_ops = {
                "允许人工模式": 1,
                "插座个数": 0,
                "原整单预估分": phys_cost,
                **{f"原预估{cn_cat}分": 0 for cn_cat in ("木作", "配件", "打包", "物流", "安装")},
                **{f"实账{cn_cat}分": -1 for cn_cat in ("木作", "配件", "打包", "物流", "安装")},
            }
            row = {
                "记录编号": rec_id,
                "参数集": "default",
                "系统识别模式": "常规五分项",
                "人工指定模式": "",
                "详情": "合成快照基准",
                **compact_ops,
            }
            std_val = phys_cost
            final_val = phys_cost if known else None

        order_additions.append(row)
        expected_orders[rec_id] = {
            "常规基准商品分": std_val,
            "规则核算商品分": final_val,
        }

    calc._unified_order_rule_expected = {
        PARAM_TABLE: {
            param_row["记录编号"]: {
                "榉木运费工厂比例百分数": 100 - int(params["榉木运费我方比例百分数"]),
            }
        },
        ORDER_CALC_TABLE: expected_orders,
    }
    return {PARAM_TABLE: [param_row], ORDER_CALC_TABLE: order_additions}


def expected_order_rule_values(calc) -> dict[str, dict[str, dict[str, Any]]]:
    return deepcopy(getattr(calc, "_unified_order_rule_expected", {}))


def apply_order_mode_override(
    normalized: dict[str, Any],
    order_id: str,
    mode: str,
    *,
    origin: str,
    note_id: int | None = None,
) -> tuple[bool, int, str]:
    """Apply a validated manual mode override to normalized facts and order_rule_rows."""
    rule_rows = normalized.get("order_rule_rows", [])
    rule_info = next((r for r in rule_rows if str(r.get("order_id")) == str(order_id)), None)
    order_fact = next((o for o in normalized.get("orders", []) if str(o.get("id")) == str(order_id)), None)
    if not rule_info or not order_fact:
        return False, 0, "未找到对应订单的计价规则记录。"
    params = normalized.get("order_rule_parameters") or load_rule_parameters()
    operands = dict(rule_info.get("operands") or {})
    operands["商品规则已知"] = int(order_fact.get("gross_cents") is not None)
    new_cost = compute_mode_cost_cents(mode, operands, params)
    if new_cost is None:
        return False, 0, "该订单实收金额未知，无法按比例或套餐指定计价模式。"

    phys_cats = {"platform", "tax", "aftersales"}
    existing = [
        c for c in normalized.get("components", [])
        if str(c.get("order_id")) == str(order_id) and c.get("category") not in phys_cats
    ]
    allocated_ids = {a.get("component_id") for a in normalized.get("allocations", [])}
    if any(c.get("id") in allocated_ids for c in existing):
        return False, 0, "该订单已有真实付款核销绑定具体分项，不能整单切换模式覆盖已核销分项。"

    old_cost = sum(
        (max(int(c.get("estimate_cents") or 0), sum(int(a.get("amount_cents") or 0) for a in c.get("actuals", [])))
         if not any(a.get("final") for a in c.get("actuals", []))
         else sum(int(a.get("amount_cents") or 0) for a in c.get("actuals", [])))
        for c in existing
    )
    normalized["components"] = [
        c for c in normalized.get("components", [])
        if not (str(c.get("order_id")) == str(order_id) and c.get("category") not in phys_cats)
    ]
    cat_map = {
        "样块固定套餐": "wood",
        "插座固定套餐": "parts",
        "退货入库仅留实损": "logistics",
        "免商品本体": "transferred_product_cost",
    }
    if mode == "常规五分项" and operands.get("五分项预估齐全"):
        for eng_cat, cn_cat in (("wood", "木作"), ("parts", "配件"), ("packing", "打包"), ("logistics", "物流"), ("install", "安装")):
            est_v = int(operands.get(f"原预估{cn_cat}分") or 0)
            has_act = bool(operands.get(f"有{cn_cat}实账"))
            act_v = int(operands.get(f"实账{cn_cat}分") or 0)
            if est_v == 0 and not has_act:
                continue
            cid = f"order:{order_id}:{eng_cat}"
            actuals = [{"id": f"manual-override-actual:{cid}", "start": 0, "quantity": 1, "amount_cents": act_v,
                        "final": True, "evidence": {"source": "manual_mode_override", "note_id": note_id}}] if has_act else []
            normalized["components"].append({
                "id": cid, "order_id": str(order_id), "month": order_fact["month"], "category": eng_cat,
                "quantity": 1, "estimate_cents": est_v, "conservative_cents": None, "actuals": actuals,
                "source_basis": {"mode": mode, "manual_override": True, "note_id": note_id},
            })
    else:
        cid = f"order:{order_id}:manual_mode"
        normalized["components"].append({
            "id": cid, "order_id": str(order_id), "month": order_fact["month"],
            "category": cat_map.get(mode, "unallocated_product_cost"),
            "quantity": 1, "estimate_cents": new_cost, "conservative_cents": None,
            "actuals": [{"id": f"manual-mode:{order_id}", "start": 0, "quantity": 1, "amount_cents": new_cost,
                         "final": True, "evidence": {"source": "manual_mode_override", "mode": mode, "note_id": note_id}}],
            "source_basis": {"mode": mode, "manual_override": True, "note_id": note_id},
        })
    normalized["gaps"] = [
        g for g in normalized.get("gaps", [])
        if g.get("id") != f"missing_custom_estimate:{order_id}"
    ]
    rule_info["operands"] = operands
    rule_info["allow_manual_mode"] = 1
    rule_info["effective_mode"] = mode
    if origin == "feishu":
        rule_info["feishu_manual_mode"] = mode
    else:
        rule_info["system_mode"] = mode
    rule_info["reason"] = f"人工指定计价模式：{mode}"
    return True, new_cost - old_cost, f"已按人工指定模式「{mode}」重算订单商品成本。"

