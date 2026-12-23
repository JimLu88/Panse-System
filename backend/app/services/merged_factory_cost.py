"""One cost owner for explicitly merged custom links. No nickname/short-number matching."""
from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy import event, or_, select
from sqlalchemy.orm import Session

from app.models.factory_recon_item import FactoryReconItem
from app.models.order import FactoryOrder, Order, OrderDetail


@dataclass(frozen=True)
class Group:
    parent: str
    number: int
    children: frozenset[str]


def estimate(order):
    """One whole-order reserve only. Never use this as a supplier payable."""
    from app.services.custom_order_reconcile_service import FALLBACK_RATE
    if (order.is_refill or order.status in ("pending_payment", "cancelled")
            or order.paid_amount is None or order.actual_cost is not None):
        return None
    net = Decimal(str(order.paid_amount)) - Decimal(str(order.refund_amount or 0))
    if net <= 0:
        return None
    return (net * FALLBACK_RATE).quantize(Decimal("0.01"))


def _invalidate(session, *_):
    session.info.pop("confirmed_factory_groups", None)


def groups(db: Session) -> dict[str, Group]:
    """Read only indexed merge candidates once per transaction, including for monthly reports."""
    cached = db.info.get("confirmed_factory_groups")
    if cached and cached[0] is db.get_transaction():
        return cached[1]
    if not event.contains(db, "after_flush", _invalidate):
        event.listen(db, "after_flush", _invalidate)
        event.listen(db, "after_soft_rollback", _invalidate)
    candidates = select(OrderDetail.order_no).where(OrderDetail.factory_delivery_state == "merged")
    rows = db.scalars(select(OrderDetail).where(
        OrderDetail.order_no.in_(candidates), OrderDetail.source == "import"))
    by_parent = defaultdict(list)
    for row in rows:
        if row.order_no == row.sub_order_no and not row.sku_name and not row.sku_code:
            continue  # Taobao master summary, never an additional product.
        by_parent[row.order_no].append(row)
    result = {}
    for parent, lines in by_parent.items():
        kept = [r for r in lines if r.factory_delivery_state == "sent" and r.factory_no]
        if len(kept) != 1 or len(lines) < 2 or not parent:
            continue
        keep = kept[0]
        target = f"merged:{keep.sub_order_no}:{keep.factory_no}"
        if not all(r.sub_order_no and (r is keep or (
                r.factory_delivery_state == "merged" and not r.factory_no
                and r.factory_delivery_key == target)) for r in lines):
            continue
        result[parent] = Group(parent, keep.factory_no, frozenset(r.sub_order_no for r in lines))
    db.info["confirmed_factory_groups"] = (db.get_transaction(), result)
    return result


def aliases(db):
    lookup = {}
    for group in groups(db).values():
        for key in group.children | {group.parent}:
            lookup[key] = group
    return lookup


def cost_group(db, order):
    if (db is None or not isinstance(order, Order) or not order.id or order.is_refill
            or order.status in ("cancelled", "pending_payment")):
        return None
    return groups(db).get(order.order_no)


def _locked_source(db, group):
    # Both manual entry and either spreadsheet route lock the same parent first.
    parent = db.scalar(select(Order).where(Order.order_no == group.parent)
                       .with_for_update().execution_options(populate_existing=True))
    if not parent or parent.is_refill or parent.status in ("cancelled", "pending_payment"):
        raise ValueError("合并主单状态待核")
    keys = group.children | {group.parent}
    if db.scalar(select(Order.id).where(Order.order_no.in_(keys), Order.id != parent.id)):
        raise ValueError("合并子单号与其他主单冲突")
    bills = list(db.scalars(select(FactoryOrder).where(
        FactoryOrder.voided_at.is_(None), or_(FactoryOrder.source_order_id == parent.id,
        FactoryOrder.platform_order_no.in_(keys))).with_for_update().execution_options(populate_existing=True)))
    if (len(bills) != 1 or bills[0].source_order_id != parent.id
            or bills[0].platform_order_no != group.parent or bills[0].factory_cost_type != "normal"):
        raise ValueError("未唯一匹配合并主单的有效工厂单")
    previous = list(db.scalars(select(FactoryReconItem).where(or_(
        FactoryReconItem.order_no.in_(keys), FactoryReconItem.extra_order_no1.in_(keys),
        FactoryReconItem.extra_order_no2.in_(keys)))))
    if any(row.order_no != group.parent or row.parent_item_id or row.resolution_kind
           or row.settle_price <= 0 for row in previous):
        raise ValueError("已有其他归属、调整或拆分明细，需人工核对")
    return parent, bills[0], previous


def _check_total(parent, bill, old, total):
    if (bill.payment_status != "unpaid" or bill.settlement_payment_id or bill.alipay_flow_no
            or bill.payment_date) and bill.factory_bill_amount != total:
        raise ValueError("已付款或核销的合并账单不能自动改金额")
    for amount in (parent.actual_cost, bill.factory_bill_amount):
        if amount is not None and amount != total and (old is None or amount != old):
            raise ValueError("已有实账与合并明细不符，需人工核对")


def manual_total(db, group, bill, amount):
    parent, current, previous = _locked_source(db, group)
    if bill.id != current.id or amount <= 0 or amount != amount.quantize(Decimal("0.01")):
        raise ValueError("请核对合并主单和整单正数金额（精确到分）")
    if previous and sum(row.settle_price for row in previous) != amount:
        raise ValueError("合并明细已有实账，请先核对明细")
    _check_total(parent, current, None, amount)
    parent.actual_cost = current.factory_bill_amount = amount


def apply_items(db, group, items):
    """Post each distinct component once. The payable and profit views mirror the same total."""
    parent, bill, previous = _locked_source(db, group)
    known = {}
    inserts = []
    for row in [*previous, *items]:
        keys = {k for k in (row.order_no, row.extra_order_no1, row.extra_order_no2) if k}
        if (not row.order_no or not keys.issubset(group.children | {group.parent})
                or row.settle_price is None or row.settle_price <= 0
                or row.settle_price != row.settle_price.quantize(Decimal("0.01"))):
            raise ValueError("存在跨主单、退补或金额不明的账单行")
        component = "".join((row.detail or "").split())
        if component in known:
            original = known[component]
            if (original.settle_price != row.settle_price or row.id is not None
                    or original.qty != row.qty or original.doc_no != row.doc_no
                    or original.order_date != row.order_date):
                raise ValueError("同一明细的金额或原账记录冲突")
            continue
        if known and (not component or "" in known or any(
                word in name for name in [component, *known] for word in ("整单", "合计", "总计"))):
            raise ValueError("整单与分项混列，需核对")
        known[component] = row
        if row.id is None:
            if row.order_no != group.parent:
                row.remark = f"原子订单号 {row.order_no}；{row.remark or ''}".rstrip("；")
            row.order_no = group.parent
            inserts.append(row)
    total = sum((r.settle_price for r in known.values()), Decimal("0"))
    old = sum(row.settle_price for row in previous) if previous else None
    _check_total(parent, bill, old, total)
    changed = bill.factory_bill_amount != total or parent.actual_cost != total
    db.add_all(inserts)
    parent.actual_cost = bill.factory_bill_amount = total
    return inserts, changed
