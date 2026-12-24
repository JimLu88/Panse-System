"""Missing generic custom-furniture estimates, replayable without DB writes.

Use the existing ERP 85% rule only when neither a saved whole price nor a
material estimate/product formula exists. Specific cost instructions and
small accessory/top-up orders stay with their existing resolvers.
"""
from decimal import Decimal, ROUND_HALF_EVEN
import re



RULE = 'erp_custom_fallback_85_20260617_missing_cost_v1'


CUSTOM_SPECS = frozenset(("大件家具定制", "中件家具定制", "小件家具定制"))
_TOPUP = "畔色木作 差价邮费补拍专链"


def closed_custom_input(order, children, price):
    """Accept a top-up only as a proved sibling of a custom furniture line.

    resolve_order_pricing checked the child total (plus explicit buyer freight).
    Keep the original numbers and notes in the raw source.
    """
    from app.services.unified_finance_pricing import money_cents, positive_quantity

    spec = str(order.get("sku") or "").strip()
    actual = [r for r in children if not (price.get("child_price_snapshots")
              and str(r.get("sub_order_no")) == str(order.get("order_no"))
              and not r.get("sku_name") and not r.get("sku_code"))]
    if spec not in CUSTOM_SPECS or any(issue in price.get("issues", []) for issue in
            ("conflicting_exact_sub_order", "child_receipts_do_not_close_to_parent")):
        return None
    names = [str(r.get("sku_name") or "").strip() for r in actual]
    if all(n in CUSTOM_SPECS for n in names) and spec != "中件家具定制" and "中件家具定制" not in names:
        return order  # the original plain generic rule (including production returns)
    if not actual and spec == "中件家具定制" and not order.get("sku_code"):
        return order
    if (price.get("issues") != ["child_product_version_unproven"] or spec not in names
            or order.get("sku_code") or order.get("parts_override") or order.get("is_refill")
            or order.get("status") not in ("paid", "signed", "shipped", "completed")):
        return None
    keys = [str(r.get("sub_order_no") or "") for r in actual]
    if (not all(keys) or len(set(keys)) != len(keys)
            or set(keys) != {x["order_id"] for x in price.get("child_price_snapshots", [])}):
        return None
    clean = dict(order)
    try:
        for r, name in zip(actual, names):
            if (r.get("sku_code") or not positive_quantity(r.get("qty"))
                    or r.get("line_status") not in (None, "", "paid", "shipped", "signed", "completed")
                    or r.get("refund_status") not in (None, "", "没有申请退款")
                    or money_cents(r.get("refund_amount")) not in (None, 0)
                    or (money_cents(r.get("amount")) or 0) <= 0):
                return None
            if name in CUSTOM_SPECS:
                continue
            if name != "1㎡" or str(r.get("product_name") or "").strip() != _TOPUP:
                return None
            auto = f"本单含{len(keys)}个商品, 其余: {_TOPUP}/{name}×{r['qty']}"
            if len(keys) == 2 and clean.get("remark") == auto:
                clean["remark"] = ""
        if money_cents(order.get("theoretical_cost")) == 0 and len(keys) > 1:
            clean["theoretical_cost"] = None  # importer aggregate of unpriced lines only
    except ValueError:
        return None
    if re.search(r"不生产|抵消|免成本|归主单|归入|补差|补拍|退单|重拍|赠品|不计成本|已含",
                 " ".join(str(clean.get(k) or "") for k in ("remark", "seller_memo", "buyer_message"))):
        return None
    return clean


def missing_custom_formula(order, oid, month, price, values, params=None):
    from app.services.unified_finance_order_rules import load_rule_parameters
    params = params or load_rule_parameters()
    pct = params["片段与定制比例百分数"]
    rate = Decimal(pct) / 100
    # Scope is the generic furniture SKU, not a marketing product name.
    if str(order.get('sku') or '').strip() not in CUSTOM_SPECS:
        return None
    if order.get('theoretical_cost') is not None or values.get('wood') is not None or values.get('parts') is not None:
        return None
    if price.get('status') in {'historical', 'current_dated', 'composed_children'}:
        return None
    if order.get('custom_surcharge') is not None:
        return None
    note = ' '.join(str(order.get(k) or '') for k in ('seller_memo', 'remark', 'buyer_message'))
    if re.search(r'成本|材料费|料费|纯材料|加价|定制费|工厂价|插座|差价|补款|定金|尾款|分期|成本归', note):
        return None
    try:
        paid = Decimal(str(order.get('paid_amount')))
        if not paid.is_finite() or paid * 100 < params["定制兜底起算分"] or paid != paid.quantize(Decimal('.01')):
            return None
    except Exception:
        return None
    # paid_amount is already the whole order, including multi-line quantities.
    # Refunds alone do not prove that produced/shipped goods were recovered;
    # confirmed stock returns are handled before this fallback in normalize_orders.
    numerator, denominator = int(rate * 100), 100
    cents = int(paid * 100)
    amount = int((Decimal(cents) * rate).quantize(Decimal(1), rounding=ROUND_HALF_EVEN))
    return {'id': f'price:{oid}:custom_whole', 'order_id': oid, 'month': month,
            'category': 'unallocated_product_cost', 'unit_amount_cents': cents,
            'quantity_numerator': numerator, 'quantity_denominator': denominator,
            'operand_ids': [], 'amount_cents': amount, 'source_version': RULE,
            'rounding_mode': 'half_even',
            'effective_on': str(order.get('order_date') or '')[:10],
            'formula_description': f'整单原实付×{pct}%；包含商品/配件/打包/物流/安装，不再乘件数'}
