"""Read-only bridge from named Alipay debits to the existing reports."""
from collections import Counter, defaultdict
from datetime import timedelta, timezone
from decimal import Decimal

from sqlalchemy import select, union_all

from app.models.finance import AlipayFlow, RefillRecord
from app.models.marketing import AfterSales, BrandMarketing, DailyOperation, OutsourcingExpense, PromotionFlow
from app.models.order import Order
from app.models.settlement import OrderSettlement
from app.services.unified_finance_platform_extras import (
    SERVICE_LABEL, debit_identity, service_order, statement_key,
)


def load_service_fees(db, coupon_context):
    """Read once per report, never write Order.platform_fee or a second payment."""
    from app.services.order_financials import accounting_order_clause
    from app.services.sales_analytics import settled_sale_clause
    f = AlipayFlow
    candidates = db.execute(select(
        f.id, f.account, f.transaction_no, f.transaction_type, f.amount, f.balance,
        f.transaction_time, f.remark, f.platform_order_no, f.reconciliation_type,
    ).where(f.remark.contains(SERVICE_LABEL), f.amount < 0)).mappings().all()
    pairs = [(service_order(r['remark']), r) for r in candidates]
    counts = Counter(debit_identity(r) for oid, r in pairs if oid)
    pairs = [(oid, r) for oid, r in pairs if oid and r['transaction_no']
             and r['account'] in ('企业号', '个体户私账') and r['reconciliation_type'] == 'platform_fee'
             and (r['platform_order_no'] or oid) == oid and counts[debit_identity(r)] == 1]
    result = {'orders': {}, 'period': []}
    if not pairs:
        return result
    # One statement mirrored in two exports, or already assigned to a different
    # expense, must not become a second cost.
    mirrors = set(db.scalars(select(OrderSettlement.pay_no).where(
        OrderSettlement.pay_no.in_([statement_key(r) for _, r in pairs]))))
    refs = union_all(*(select(m.alipay_flow_no.label('ref')) for m in (
        AfterSales, DailyOperation, RefillRecord, OutsourcingExpense, BrandMarketing, PromotionFlow
    ))).subquery()
    used = set(db.scalars(select(refs.c.ref).where(refs.c.ref.in_(
        [r['transaction_no'] for _, r in pairs]))))
    eligible = ((Order.is_refill.is_(False) & accounting_order_clause()) |
                (Order.is_refill.is_(True) & settled_sale_clause()))
    orders = {o.order_no: (o, active) for o, active in db.execute(
        select(Order, eligible).where(Order.order_no.in_({oid for oid, _ in pairs})))}
    grouped = defaultdict(list)
    for oid, flow in pairs:
        if statement_key(flow) not in mirrors and flow['transaction_no'] not in used:
            grouped[oid].append(flow)
    for oid, entries in grouped.items():
        order, active = orders.get(oid, (None, False))
        if active and order.order_date:
            total = sum(-e['amount'] for e in entries)
            state = order.platform_field_state or {}
            if state.get('platform_fee_basis') == 'confirmed_amount' and order.platform_fee:
                # A confirmed whole fee may include this debit. No speculative addition.
                continue
            evidence = (coupon_context or {}).get('evidence', {}).get(oid, {})
            result['orders'][oid] = (total, evidence.get('basic') if evidence.get('has_basic') else None)
            continue
        # This order contributes no platform row to either the sales or refill
        # report. Keep only the actual service charge, even after a full return.
        for e in entries:
            dt = e['transaction_time']
            day = order.order_date if order else None
            if not day and dt:
                day = (dt.astimezone(timezone(timedelta(hours=8))) if dt.tzinfo else dt).date()
            if day:
                result['period'].append(dict(id='platform-extra:'+str(e['id']), date=day.isoformat(),
                    category='平台费用', item=SERVICE_LABEL + ' ' + oid + ('' if order else '（原单待核）'),
                    amount=-e['amount'], transaction_no=e['transaction_no']))
    return result


def operating_expenses(db, start, end, coef):
    from app.services import recognized_expense_service
    data = recognized_expense_service.summary(db, start, end)
    for row in coef.get('service_fees', {}).get('period', ()):
        if start.isoformat() <= row['date'] <= end.isoformat():
            data['items'].append(dict(row, amount=float(row['amount'])))
            data['total'] += row['amount']
    return data
