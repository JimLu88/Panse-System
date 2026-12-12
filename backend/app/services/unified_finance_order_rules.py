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
ORDER_AUDIT_TABLE = "calculation_13"
RULE_VERSION = "order-rules-5mode-20261212-v3"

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
    "保证金退款归位开关",
    "多子单退货剔除开关",
    "多子单退货容差分",
    "定制凑价单价阈值分",
    "床含铺板截止日整数",
    "床含铺板实账门槛分",
    "退货待处置计损百分数",
    "小红书收入计入利润", "小红书生效日", "小红书截止日",
    "插座销售计数单位分", "插座无数量上限分", "插座每件实收上限分", "退货入库复核门槛分",
)

ORDER_RULE_TEXT_FIELDS = (
    "参数集",
    "系统识别模式",
    "人工指定模式",
)

# Compact operand set on calculation_02 (keeps total columns well within 100-field budget
# across multiple sharded formula generations). Settled actuals use -1 when absent and >=0 in fen.
ORDER_RULE_NUMERIC_FIELDS = (
    "商品金额齐全", "木作余估分", "配件余估分", "打包余估分", "物流余估分", "安装余估分",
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

ORDER_AUDIT_NUMERIC_FIELDS = (
    "下单日整数",
    "淘宝原表退款分",
    "保证金归位退款分",
    "表内原配件预估分",
    "产品表床铺板分",
    "实账木作分",
    "实账配件分",
    "已退子单预估分",
    "凑价放大虚增分",
)

SAMPLE_KEYWORDS = ("样块", "小样", "样品")
BARTER_MARKER = "【已核实博主置换·计入订单】"
REFUND_KEEP_COST_MARKERS = ("【已确认退款保留成本】", "订单全额退款但成本已发生")
_CLONE_SKU_SUFFIX_RE = re.compile(r"[A-Za-z]\d+\s*$")
_FURNITURE_DIMENSION_RE = re.compile(r"\d+(?:\.\d+)?\s*(?:米|m|cm|厘米|mm)(?![A-Za-z])", re.IGNORECASE)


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


def resolve_pure_socket_package_qty(full_note: str, gross_cents: int | None, params=None) -> int | None:
    """Return socket quantity for pure 100-yuan-multiple socket addon orders, or None if mixed/furniture.

    Guards against high-value custom furniture orders (e.g. 5,100 CNY with '1.7米长...再加个插座')
    being divided by 100 into 51 sockets.
    """
    params = params or load_rule_parameters()
    increment = params["插座销售计数单位分"]
    if not (gross_cents and gross_cents > 0 and gross_cents % increment == 0):
        return None
    from app.services.custom_order_reconcile_service import is_pure_socket_addon, socket_qty_explicit
    if not is_pure_socket_addon(full_note) or _FURNITURE_DIMENSION_RE.search(full_note):
        return None
    explicit_qty = socket_qty_explicit(full_note)
    if explicit_qty is not None:
        return explicit_qty if gross_cents <= explicit_qty * params["插座每件实收上限分"] else None
    if gross_cents <= params["插座无数量上限分"]:
        return max(1, gross_cents // increment)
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

    from datetime import date

    def raw(key):
        value = s.get(key)
        return "" if value is None else str(value).strip()

    def pos_cents(key, default_yuan):
        value = Decimal(raw(key) or default_yuan)
        if (not value.is_finite() or value < 0 or value > 999999999 or
                value != value.quantize(Decimal('0.01')) or
                (value == 0 and key in ('fin_sample_paid_divisor','fin_socket_increment'))):
            raise ValueError(f"无效金额或除数 {key}")
        return money_cents(value)

    def pct_int(key, default_pct):
        value = Decimal(raw(key) or str(default_pct))
        if not value.is_finite() or value != value.to_integral_value() or not 0 <= value <= 100:
            raise ValueError(f"需要 0 到 100 的整数百分比 {key}")
        return int(value)

    def flag_int(key, default_on):
        text = raw(key).lower()
        if not text:
            return default_on
        if text not in ('1','0','true','false','on','off','yes','no'):
            raise ValueError(f"无效开关 {key}")
        return int(text in ('1','true','on','yes'))

    def day_int(key, default_ymd):
        text = raw(key) or str(default_ymd)
        if not re.fullmatch(r"20[0-9]{2}(?:[0-9]{4}|-[0-9]{2}-[0-9]{2}|/[0-9]{2}/[0-9]{2})", text):
            raise ValueError(f"无效日期 {key}")
        ymd = text.replace('/', '').replace('-', '')
        date(int(ymd[:4]), int(ymd[4:6]), int(ymd[6:]))
        return int(ymd)

    start = day_int("fin_xhs_income_from", 20260101)
    end = day_int("fin_xhs_income_until", 20261231)
    if start > end:
        raise ValueError("小红书收入起止日倒置")
    return {
        "小红书收入计入利润": flag_int("fin_xhs_income_enabled", 1),
        "小红书生效日": start, "小红书截止日": end,
        "样块单块木作分": pos_cents("fin_sample_wood_unit", "6"),
        "样块每单打包分": pos_cents("fin_sample_packing", "2"),
        "样块每单运费分": pos_cents("fin_sample_freight", "5"),
        "样块除数分": pos_cents("fin_sample_paid_divisor", "21"),
        "样块实付上限分": pos_cents("fin_sample_max_paid", "200"),
        "插座销售计数单位分": pos_cents("fin_socket_increment","100"),
        "插座无数量上限分": pos_cents("fin_socket_implicit_max","500"),
        "插座每件实收上限分": pos_cents("fin_socket_unit_max","150"),
        "退货入库复核门槛分": pos_cents("fin_return_review_threshold","500"),
        "插座单价分": pos_cents("fin_socket_unit", "55"),
        "插座每单运费分": pos_cents("fin_socket_freight", "8"),
        "片段与定制比例百分数": pct_int("fin_custom_pct", 85),
        "纯材料比例百分数": pct_int("fin_material_pct", 80),
        "小额片段阈值分": pos_cents("fin_fragment_limit", "500"),
        "片段成本占比百分数": pct_int("fin_fragment_pct", 50),
        "定制兜底起算分": pos_cents("fin_custom_min", "1500"),
        "榉木运费我方比例百分数": pct_int("fin_beech_freight_our_pct", 30),
        "本批榉木运费原总额分": 0,
        "本批榉木运费我方合计分": 0,
        "保证金退款归位开关": flag_int("fin_margin_refund_reclassify_on", 1),
        "多子单退货剔除开关": flag_int("fin_suborder_refund_exclude_on", 1),
        "多子单退货容差分": pos_cents("fin_suborder_refund_tol_yuan", "1"),
        "定制凑价单价阈值分": pos_cents("fin_custom_unit_qty_max_yuan", "1000"),
        "床含铺板截止日整数": day_int("fin_bed_slat_included_until", 20261112),
        "床含铺板实账门槛分": pos_cents("fin_bed_slat_actual_min_yuan", "2350"),
        "退货待处置计损百分数": pct_int("fin_return_pending_loss_pct", 100),
    }


def order_day_int(value: Any) -> int:
    raw = re.sub(r"[^0-9]", "", str(value or "")[:10])
    if len(raw) == 8:
        try:
            v = int(raw)
            if 20000101 <= v <= 20991231:
                return v
        except ValueError:
            pass
    return 0


_CHERRY_BED_PREFIXES = ("PPS2633010", "PPS2633011", "PPS2633012", "2633010", "2633011", "2633012")


def bed_slat_component_cents(
    sku_code: str | None,
    sku_name: str | None,
    product_name: str | None,
    raw_parts_est_cents: int | None,
) -> int:
    """Return product-table bed-slat cents included in external_parts_cost for cherry-wood beds.

    Matches 20261007家具产品表.xlsx (工厂价 R55-R79):
      - Beech slats (榉木铺板): 1.2m=590, 1.35m=610, 1.5m=630, 1.8m=650 CNY
      - Pine slats  (松木铺板): 1.2m=160, 1.35m/1.5m=180, 1.8m=200 CNY
    """
    if raw_parts_est_cents is None or raw_parts_est_cents <= 0:
        return 0
    sc = str(sku_code or "").strip()
    sn = str(sku_name or "").strip()
    pn = str(product_name or "").strip()
    if "床头柜" in sn or ("床头柜" in pn and "床" not in sn):
        return 0
    is_cherry_bed = any(sc.startswith(p) for p in _CHERRY_BED_PREFIXES) or (
        any(k in f"{sn} {pn}" for k in ("箱体床", "齐边床", "静音床")) and "樱桃木" in f"{sn} {pn}"
    )
    if not is_cherry_bed:
        return 0
    tail2 = sc[-2:] if len(sc) >= 2 and sc[-2:].isdigit() else ""
    is_pine = "松木铺板" in sn or (
        any(sc.startswith(p) for p in ("PPS2633010", "PPS2633011", "2633010", "2633011"))
        and tail2 in {"15", "16", "17", "18"}
    )
    text = f"{sn} {pn}"
    if "1.2米" in text or "120" in text or tail2 in {"11", "15", "19"}:
        slat = 16000 if is_pine else 59000
    elif "1.35米" in text or "135" in text or tail2 in {"12", "16", "20"}:
        slat = 18000 if is_pine else 61000
    elif "1.5米" in text or "150" in text or tail2 in {"13", "17", "21"} or (sc.startswith("PPS2633012") and tail2 == "11"):
        slat = 18000 if is_pine else 63000
    elif "1.8米" in text or "180" in text or tail2 in {"14", "18", "22"} or (sc.startswith("PPS2633012") and tail2 == "12"):
        slat = 20000 if is_pine else 65000
    else:
        slat = 18000 if is_pine else 63000
    # Special check for PPS2633012032711 (1.5m 箱体床软包=63000) & PPS2633012032712 (1.8m=65000)
    if sc == "PPS2633012032711":
        slat = 63000
    elif sc in {"PPS2633012032712", "PPS2633012032714"}:
        slat = 65000
    elif sc == "PPS2633012032713":
        slat = 63000
    return slat if raw_parts_est_cents >= slat else 0


def compute_bed_slat_deduction_cents(
    day_int: int,
    slat_cents: int,
    raw_parts_est_cents: int,
    actual_wood_cents: int | None,
    has_actual_parts: bool,
    params: dict[str, int],
) -> int:
    """Exact integer-fen mirror of calculation_02 formula 床铺板去重扣减分."""
    if (
        slat_cents > 0
        and day_int > 0
        and day_int <= int(params.get("床含铺板截止日整数", 20261112))
        and actual_wood_cents is not None
        and actual_wood_cents >= int(params.get("床含铺板实账门槛分", 235000))
        and not has_actual_parts
    ):
        return min(max(0, int(raw_parts_est_cents)), int(slat_cents))
    return 0


_CUSTOM_UNIT_KW = ("定制", "咨询", "专拍", "1㎡", "补差", "差价", "改尺寸", "微调")


def is_unit_priced_custom_line(sku_code: str | None, product_code: str | None, sku_name: str | None) -> bool:
    if is_custom_order_sku(sku_code, product_code):
        return True
    sn = str(sku_name or "").strip()
    return any(k in sn for k in _CUSTOM_UNIT_KW)


def find_unique_amount_subset(
    children: list[dict[str, Any]],
    target_cents: int,
    tol_cents: int,
) -> list[dict[str, Any]] | None:
    """Return the unique proper non-empty subset of children summing to target_cents ± tol_cents."""
    n = len(children)
    if n < 2 or n > 14 or target_cents <= 0:
        return None
    amounts = []
    for c in children:
        try:
            amt = money_cents(c.get("amount"))
        except ValueError:
            amt = None
        if amt is None or amt <= 0:
            return None
        amounts.append(amt)
    matches = []
    for mask in range(1, (1 << n) - 1):
        s = sum(amounts[i] for i in range(n) if (mask >> i) & 1)
        if abs(s - target_cents) <= tol_cents:
            matches.append([children[i] for i in range(n) if (mask >> i) & 1])
            if len(matches) > 1:
                return None
    return matches[0] if len(matches) == 1 else None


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

    # Full refund (at least the full gross) without explicit keep-cost / started-custom-production marker
    if (
        gross_cents is not None
        and gross_cents > 0
        and refund_cents is not None
        and refund_cents >= gross_cents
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
    pure_sq = resolve_pure_socket_package_qty(full_note, gross_cents, params)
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
    if ORDER_AUDIT_TABLE in getattr(calc.client, "state", {}).get("tables", {}):
        existing_audit = calc.prepare_fields(ORDER_AUDIT_TABLE)
        audit_specs = [field("参数集")] + [field(n, 2, formatter="0") for n in ORDER_AUDIT_NUMERIC_FIELDS]
        for spec in audit_specs:
            if spec["field_name"] not in existing_audit:
                calc.ensure_input_field(ORDER_AUDIT_TABLE, spec)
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
        f'(IF({r("实账木作分")}>=0,{r("实账木作分")}+{r("木作余估分")},{r("原预估木作分")})'
        f'+IF({r("实账配件分")}>=0,{r("实账配件分")}+{r("配件余估分")},{r("原预估配件分")})'
        f'+IF({r("实账打包分")}>=0,{r("实账打包分")}+{r("打包余估分")},{r("原预估打包分")})'
        f'+IF({r("实账物流分")}>=0,{r("实账物流分")}+{r("物流余估分")},{r("原预估物流分")})'
        f'+IF({r("实账安装分")}>=0,{r("实账安装分")}+{r("安装余估分")},{r("原预估安装分")}))'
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
        f'IF({r("商品金额齐全")}=0,"待核金额",IF({mode}="免商品本体",0,'
        f'IF({mode}="退货入库仅留实损",{returned_expr},'
        f'IF({mode}="样块固定套餐",{sample_expr},'
        f'IF({mode}="插座固定套餐",{socket_expr},'
        f'IF({mode}="纯实账直取",{pure_actual_expr},'
        f'IF({mode}="纯材料比例80%",{ratio80_expr},'
        f'IF({mode}="片段比例85%",{ratio85_expr},'
        f'IF({mode}="定制兜底85%",{floor85_expr},{std_cost})))))))))',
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

    tables_state = getattr(calc.client, "state", {}).get("tables", {})
    if ORDER_AUDIT_TABLE in tables_state:
        akey = ORDER_AUDIT_TABLE
        ar = lambda name: calc.ref(akey, name)
        aparam = lambda col: calc.filtered(PARAM_TABLE, col, akey, p_matches)
        calc.formula(
            akey,
            "参数核算有效退款分",
            f'({ar("淘宝原表退款分")}+IF({aparam("保证金退款归位开关")}=1,{ar("保证金归位退款分")},0))',
        )
        calc.formula(
            akey,
            "床铺板去重扣减分",
            f'IF(AND({ar("产品表床铺板分")}>0,{ar("下单日整数")}>0,'
            f'{ar("下单日整数")}<={aparam("床含铺板截止日整数")},'
            f'{ar("实账木作分")}>={aparam("床含铺板实账门槛分")},{ar("实账配件分")}<0),'
            f'MIN({ar("表内原配件预估分")},{ar("产品表床铺板分")}),0)',
        )
        calc.formula(
            akey,
            "子单与凑价去重扣减分",
            f'(IF({aparam("多子单退货剔除开关")}=1,{ar("已退子单预估分")},0)'
            f'+IF({aparam("定制凑价单价阈值分")}>0,{ar("凑价放大虚增分")},0))',
        )
        if "calculation_12" in tables_state:
            calc.formula(
                akey,
                "退货台账联动计损分",
                calc.filtered("calculation_12", "本单退货总计损分", akey, [("批次", "批次"), ("订单编号", "订单编号")]),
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
    tables_state = getattr(calc.client, "state", {}).get("tables", {})
    has_c12 = "calculation_12" in tables_state
    has_c13 = ORDER_AUDIT_TABLE in tables_state
    disposal_loss_by_oid = {
        str(d["id"]): int(d.get("total_loss_cents") or 0)
        for d in result.get("datasets", {}).get("return_disposals", [])
        if isinstance(d, dict) and d.get("id")
    }
    order_additions = []
    audit_rows = []
    expected_orders = {}
    expected_audit = {}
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

            operands["原实付输入分"] = item.get("receipt_gross_cents", item.get("gross_cents")) or 0
            operands["原退款输入分"] = item.get("receipt_refund_cents", item.get("refund_cents")) or 0
            operands["商品规则已知"] = int(item.get("gross_cents") is not None)
            std_val = compute_mode_cost_cents("常规五分项", operands, params)
            final_val = compute_mode_cost_cents(eff_mode, operands, params)
            if item.get("gross_cents") is None:
                final_val = None
            detail_parts = [str(rule_info.get("product_label") or "").strip(), str(rule_info.get("reason") or "").strip()]
            day_i = int(operands.get("下单日整数") or order_day_int(item.get("order_date")))
            margin_ref = int(operands.get("保证金归位退款分") or 0)
            total_ref = int(item.get("refund_cents") or 0)
            tb_ref = int(operands.get("淘宝原表退款分") if "淘宝原表退款分" in operands else max(0, total_ref - margin_ref))
            raw_parts_est = int(operands.get("表内原配件预估分") if "表内原配件预估分" in operands else (operands.get("原预估配件分") or 0))
            slat_c = int(operands.get("产品表床铺板分") or 0)
            ref_sub_c = int(operands.get("已退子单预估分") or 0)
            qty_inf_c = int(operands.get("凑价放大虚增分") or 0)
            compact_ops = {
                "允许人工模式": int(operands.get("允许人工模式", 1)),
                "插座个数": int(operands.get("插座个数") or 0),
                "原整单预估分": 0 if operands.get("五分项预估齐全") else int(operands.get("原整单预估分") or 0),
            }
            for cn_cat in ("木作", "配件", "打包", "物流", "安装"):
                compact_ops[f"原预估{cn_cat}分"] = int(operands.get(f"原预估{cn_cat}分") or 0)
                compact_ops[f"实账{cn_cat}分"] = int(operands[f"实账{cn_cat}分"]) if operands.get(f"有{cn_cat}实账") else -1
            audit_ops = {
                "下单日整数": day_i,
                "淘宝原表退款分": tb_ref,
                "保证金归位退款分": margin_ref,
                "表内原配件预估分": raw_parts_est,
                "产品表床铺板分": slat_c,
                "实账木作分": compact_ops["实账木作分"],
                "实账配件分": compact_ops["实账配件分"],
                "已退子单预估分": ref_sub_c,
                "凑价放大虚增分": qty_inf_c,
            }
            detail_str = "｜".join(p for p in detail_parts if p)
            row = {
                "记录编号": rec_id,
                "参数集": "default",
                "系统识别模式": str(rule_info["system_mode"]),
                "人工指定模式": str(rule_info.get("feishu_manual_mode") or ""),
                "详情": detail_str,
                **compact_ops,
            }
        else:
            gross = item.get("gross_cents")
            known = gross is not None
            phys_cost = sum(int(c.get("cost_cents") or 0) for c in comp_by_order.get(oid, []))
            tb_ref = int(item.get("refund_cents") or 0)
            compact_ops = {
                "允许人工模式": 1,
                "插座个数": 0,
                "原整单预估分": phys_cost,
                **{f"原预估{cn_cat}分": 0 for cn_cat in ("木作", "配件", "打包", "物流", "安装")},
                **{f"实账{cn_cat}分": -1 for cn_cat in ("木作", "配件", "打包", "物流", "安装")},
            }
            audit_ops = {
                "下单日整数": order_day_int(item.get("order_date")),
                "淘宝原表退款分": tb_ref,
                "保证金归位退款分": 0,
                "表内原配件预估分": 0,
                "产品表床铺板分": 0,
                "实账木作分": -1,
                "实账配件分": -1,
                "已退子单预估分": 0,
                "凑价放大虚增分": 0,
            }
            detail_str = "合成快照基准"
            row = {
                "记录编号": rec_id,
                "参数集": "default",
                "系统识别模式": "常规五分项",
                "人工指定模式": "",
                "详情": detail_str,
                **compact_ops,
            }
            std_val = phys_cost
            final_val = phys_cost if known else None

        own = comp_by_order.get(oid, [])
        complete = item.get("gross_cents") is not None and all(c.get("cost_cents") is not None for c in own)
        row["商品金额齐全"] = int(complete)
        if not complete:
            final_val = None
        for cat, label in cat_map.items():
            row[f"{label}余估分"] = 0
            matched = [c for c in own if c["category"] == cat]
            if len(matched) != 1 or not complete:
                continue
            c = matched[0]
            # Separate the stored actual from the uncovered part of this component.
            if row[f"实账{label}分"] >= 0 and c.get("reserve_cents"):
                row[f"实账{label}分"] = int(c.get("actual_cents") or 0)
                row[f"{label}余估分"] = c["reserve_cents"]
        order_additions.append(row)
        expected_orders[rec_id] = {
            "常规基准商品分": std_val,
            "规则核算商品分": final_val,
        }
        if has_c13:
            audit_rows.append(
                {
                    **calc.base_row(
                        {
                            "id": oid,
                            "order_no": oid,
                            "order_id": oid,
                            "month": str(item.get("month") or ""),
                            "category": "参数去重核对",
                        }
                    ),
                    "参数集": "default",
                    "详情": detail_str,
                    **audit_ops,
                }
            )
            exp_eff_ref = audit_ops["淘宝原表退款分"] + (
                audit_ops["保证金归位退款分"] if int(params.get("保证金退款归位开关", 1)) == 1 else 0
            )
            exp_slat_ded = compute_bed_slat_deduction_cents(
                audit_ops["下单日整数"],
                audit_ops["产品表床铺板分"],
                audit_ops["表内原配件预估分"],
                audit_ops["实账木作分"] if audit_ops["实账木作分"] >= 0 else None,
                audit_ops["实账配件分"] >= 0,
                params,
            )
            exp_sub_ded = (
                (audit_ops["已退子单预估分"] if int(params.get("多子单退货剔除开关", 1)) == 1 else 0)
                + (audit_ops["凑价放大虚增分"] if int(params.get("定制凑价单价阈值分", 100000)) > 0 else 0)
            )
            exp_audit_row = {
                "参数核算有效退款分": exp_eff_ref,
                "床铺板去重扣减分": exp_slat_ded,
                "子单与凑价去重扣减分": exp_sub_ded,
            }
            if has_c12:
                exp_audit_row["退货台账联动计损分"] = disposal_loss_by_oid.get(oid, 0)
            expected_audit[rec_id] = exp_audit_row

    expected_map: dict[str, dict[str, dict[str, Any]]] = {
        PARAM_TABLE: {
            param_row["记录编号"]: {
                "榉木运费工厂比例百分数": 100 - int(params["榉木运费我方比例百分数"]),
            }
        },
        ORDER_CALC_TABLE: expected_orders,
    }
    out_rows: dict[str, list[dict[str, Any]]] = {
        PARAM_TABLE: [param_row],
        ORDER_CALC_TABLE: order_additions,
    }
    if has_c13:
        expected_map[ORDER_AUDIT_TABLE] = expected_audit
        out_rows[ORDER_AUDIT_TABLE] = audit_rows
    calc._unified_order_rule_expected = expected_map
    return out_rows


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
    if mode not in VALID_MODES:
        return False, 0, "无效计价模式。"
    if not rule_info.get("allow_manual_mode",1):
        return False, 0, "此单不允许覆盖原模式。"
    if any(str(row.get("order_id") or row.get("id")) == str(order_id) for row in normalized.get("return_disposals", [])):
        return False, 0, "退货单请在退货台账核对，不能用整单模式改写损失。"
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

    if any(c.get("actuals") for c in existing):
        return False, 0, "已有实际凭据，需逐分项核对，禁止整单覆盖。"
    if mode in ("纯实账直取", "免商品本体", "退货入库仅留实损"):
        return False, 0, "清零或实账必须有对应明细，不能只凭模式确认。"
    if mode == "常规五分项" and not operands.get("五分项预估齐全"):
        return False, 0, "缺少分项，保留原估算并待核。"
    if mode == "插座固定套餐" and not operands.get("插座个数"):
        return False, 0, "没有插座数量依据。"
    if mode == "样块固定套餐" and not operands.get("样块标识"):
        return False, 0, "没有样块依据。"
    if mode in ("片段比例85%","定制兜底85%","纯材料比例80%") and order_fact.get("income_deferred"):
        return False, 0, "暂缓订单不允许由经营收入反推成本。"
    if new_cost <= 0 or any(operands.get(f"有{c}实账") for c in ("木作","配件","打包","物流","安装")):
        return False, 0, "模式不能清零成本或覆盖原始实账。"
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
            "actuals": [],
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

