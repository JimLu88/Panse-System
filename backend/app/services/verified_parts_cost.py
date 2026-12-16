"""Replace only evidenced purchase components, never trust the mixed actual_parts total."""
from decimal import Decimal
from datetime import date
import re

from sqlalchemy import select

from app.models.order import PartPurchase
from app.models.pricing import PricingSku


def recorded_rock_allowance(remark, ship_date, quantity, base):
    """Read the existing dated seller decision, never infer from the current price."""
    note = re.search(
        r'(\d{4}-\d{2}-\d{2})起发货：每张砂白色岩板(\d+(?:\.\d+)?)元、'
        r'3M胶(\d+(?:\.\d+)?)元、静音棉(\d+(?:\.\d+)?)元。',
        remark or '')
    note_matches = False
    if note and ship_date:
        try:
            effective = date.fromisoformat(note.group(1))
            component_prices = [Decimal(note.group(i)) for i in (2,3,4)]
            note_matches = (ship_date >= effective
                            and all(v >= 0 for v in component_prices)
                            and sum(component_prices) * quantity == base)
        except ValueError:
            pass
    return component_prices[0] * quantity if note_matches else None


def verified_rock_cost(db, order):
    """Existing reviewed rock-slip ledger: one order, paid, with payment evidence.

    A reviewed slip replaces that SKU's rock allowance only. Other accessories
    remain estimated. An arbitrary related_order_no or actual_parts is not proof.
    """
    if db is None or not order.sku_code or order.est_parts is None:
        return None
    from app.models.pricing_ext import PricingSkuCosts
    receipts = list(db.scalars(select(PartPurchase).where(
        PartPurchase.related_order_no == order.order_no,
        PartPurchase.purchase_type == '岩板纸单逐单已付',
        PartPurchase.payment_status == 'paid',
        PartPurchase.alipay_flow_no.isnot(None),
    )))
    receipts = [p for p in receipts if (p.alipay_flow_no or '').strip()]
    if not receipts:
        return None
    sku = db.scalar(select(PricingSku).where(PricingSku.sku_code == order.sku_code))
    costs = db.scalar(select(PricingSkuCosts).where(PricingSkuCosts.sku_code == order.sku_code))
    if (sku is None or costs is None or not sku.external_parts_cost
            or costs.rock_slab is None or order.qty is None or order.qty <= 0):
        return None
    # No nearest-size fallback and no implicit multi-order/partial-piece allocation.
    quantity = Decimal(str(order.qty))
    base = Decimal(str(order.est_parts))
    allowance = Decimal(str(costs.rock_slab)) * quantity
    basis = 'exact_sku_components'
    # Historical orders can carry an explicitly approved component price that
    # differs from today's pricing table. Require all three amounts, effective
    # shipment date and the stored estimate to agree; never use buyer messages.
    recorded = recorded_rock_allowance(order.remark, order.ship_date, quantity, base)
    if recorded is not None:
        allowance = recorded
        basis = 'recorded_order_component_decision'
    elif base != (Decimal(str(sku.external_parts_cost)) * quantity).quantize(Decimal('.01')):
        return None
    if sum((Decimal(str(p.qty or 0)) for p in receipts), Decimal(0)) != quantity:
        return None
    # Duplicate receipt identities cannot silently charge the same source twice.
    identities = [(p.alipay_flow_no, p.source_file_id, p.remark) for p in receipts]
    if len(set(identities)) != len(identities):
        return None
    amounts = [p.amount for p in receipts]
    if any(v is None or v <= 0 for v in amounts):
        return None
    if allowance < 0 or allowance > base:
        return None
    actual = sum((Decimal(str(v)) for v in amounts), Decimal(0))
    return {'amount': base - allowance + actual, 'actual_rock': actual,
            'replaced_estimate': allowance, 'remaining_estimate': base - allowance,
            'purchase_nos': [p.purchase_no for p in receipts], 'estimate_basis': basis}
