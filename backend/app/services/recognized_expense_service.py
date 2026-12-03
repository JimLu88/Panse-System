"""Explicitly recognized period expenses; raw cash/classification is not a cost.

Payroll, tax, rent, procurement and service payments already covered by order
costs must be settled against their original ledgers, not tagged here again.
"""
from decimal import Decimal
from sqlalchemy import select
from app.models.marketing import DailyOperation

RECOGNIZED = '已核实期间费用'


def summary(db, start, end):
    rows = db.scalars(select(DailyOperation).where(
        DailyOperation.expense_type == RECOGNIZED,
        DailyOperation.record_date >= start,
        DailyOperation.record_date <= end,
    ).order_by(DailyOperation.record_date, DailyOperation.id)).all()
    total = Decimal('0')
    items = []
    seen = set()
    for row in rows:
        # A payment may be imported again but can be recognized only once.
        key = (row.payment_account, row.alipay_flow_no)
        if row.alipay_flow_no and key in seen:
            raise ValueError('日常费用存在重复流水，请合并核销记录后重算')
        if row.alipay_flow_no:
            seen.add(key)
        amount = Decimal(str(row.amount or 0))
        total += amount
        items.append({'id':row.id, 'date':row.record_date.isoformat(),
                      'category':row.category, 'item':row.item,
                      'amount':float(amount), 'transaction_no':row.alipay_flow_no})
    return {'total':total, 'items':items}
