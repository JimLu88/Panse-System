"""Missing generic custom-furniture estimates, replayable without DB writes.

Use the existing ERP 85% rule only when neither a saved whole price nor a
material estimate/product formula exists. Specific cost instructions and
small accessory/top-up orders stay with their existing resolvers.
"""
from decimal import Decimal, ROUND_HALF_EVEN
import re



RULE = 'erp_custom_fallback_85_20260617_missing_cost_v1'


def missing_custom_formula(order, oid, month, price, values, params=None):
    from app.services.unified_finance_order_rules import load_rule_parameters
    params = params or load_rule_parameters()
    pct = params["片段与定制比例百分数"]
    rate = Decimal(pct) / 100
    # Scope is the generic furniture SKU, not a marketing product name.
    if str(order.get('sku') or '').strip() not in {'大件家具定制', '小件家具定制'}:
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
