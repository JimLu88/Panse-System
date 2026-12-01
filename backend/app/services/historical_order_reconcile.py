"""Reconcile a fresh official historical master CSV; never create orders or cash flows.

Run with --file, --shop-id, --start, --end, --observed-at and --output.
First run previews. --apply requires the unchanged preview and current DB values.
The operator exports via 三个月前 → 导出/下载历史订单, not the daily three reports.
"""
import argparse
import csv
import hashlib
import io
import json
import re
import subprocess
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path

STATUSES = {"交易成功": "signed", "交易关闭": "cancelled",
            "卖家已发货，等待买家确认": "shipped", "卖家已发货,等待买家确认": "shipped",
            "买家已付款，等待卖家发货": "paid", "买家已付款,等待卖家发货": "paid",
            "等待买家付款": "pending_payment"}


def audit_guard(order):
    """A reviewed difference expires as soon as its business context changes."""
    return {f: str(getattr(order, f)) if getattr(order, f) is not None else None
            for f in ('order_no', 'order_date', 'platform', 'shop', 'status',
                      'paid_amount', 'refund_amount', 'shop_received_amount',
                      'tracking_no', 'carrier')}


def reviewed_difference(order, field, official):
    audit = (order.platform_field_state or {}).get('historical_audit_v1') or {}
    if not audit.get('evidence_sha256') or audit.get('guard') != audit_guard(order):
        return False
    return any(r.get('field') == field and r.get('official') == str(official)
               for r in audit.get('reviewed', []))


def parse(raw, shop_id, start, end, shop_names):
    for encoding in ("utf-8-sig", "gb18030"):
        try:
            content = raw.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    else:
        raise ValueError("unsupported_encoding")
    reader = csv.DictReader(io.StringIO(content))
    required = {"订单编号", "订单状态", "订单创建时间", "店铺Id", "店铺名称", "打款商家金额", "确认收货时间"}
    if not required <= set(reader.fieldnames or []):
        raise ValueError("not_official_historical_master")
    rows = []
    seen = set()
    for row in reader:
        no = row["订单编号"].strip().removeprefix("'")
        if not re.fullmatch(r"\d{10,30}", no) or no in seen:
            raise ValueError("invalid_or_duplicate_order")
        seen.add(no)
        # Official history exports may leave every shop ID blank. Require the
        # exact exported shop name even then; a populated ID must also match.
        exported_id = row["店铺Id"].strip().removeprefix("'")
        if (exported_id and exported_id != shop_id) or row['店铺名称'].strip() not in shop_names:
            raise ValueError("shop_mismatch")
        day = datetime.fromisoformat(row["订单创建时间"]).date()
        if not date.fromisoformat(start) <= day <= date.fromisoformat(end):
            raise ValueError("date_outside_scope")
        if row["订单状态"] not in STATUSES:
            raise ValueError("unknown_status")
        value = row["打款商家金额"].strip()
        amount = None
        if value:
            value = value.removesuffix("元").replace(",", "").removeprefix("¥").removeprefix("￥").strip()
            amount = Decimal(value)
            if not amount.is_finite() or amount < 0 or amount != amount.quantize(Decimal('.01')):
                raise ValueError("invalid_amount")
        confirmed = row['确认收货时间'].strip()
        confirmed_date = datetime.fromisoformat(confirmed).date().isoformat() if confirmed else None
        tracking = row.get('物流单号', '').strip().removeprefix('No:').strip()
        if tracking == no:  # Item exports may repeat the order ID as tracking.
            raise ValueError('order_id_is_not_tracking')
        rows.append({"order_no": no, "order_date": day.isoformat(),
                     "status": STATUSES[row["订单状态"]],
                     "shop_received_amount": str(amount) if amount is not None else None,
                     "customer_confirmed_date": confirmed_date,
                     "tracking_no": tracking or None, 'carrier': row.get('物流公司', '').strip() or None,
                     "shop_id": exported_id or None, 'shop_name': row['店铺名称'].strip()})
    if not rows:
        raise ValueError("empty_report")
    return rows


def reconcile_in_session(db, payload, apply=False, expected=None):
    # Imports inside the container only. Keep the parser independently testable.
    from app.models.order import Order
    from app.models.field_change import FieldChange
    from app.services.field_change_service import human_pks
    lock_fields = ('status', 'paid_amount', 'refund_amount', 'buyer_payable_amount', 'shop_received_amount')
    locked = set().union(*(human_pks(db, table='orders', field=f) for f in lock_fields))
    status_locked = human_pks(db, table='orders', field='status')
    extra_locks = {f: human_pks(db, table='orders', field=f)
                   for f in ('customer_confirmed_date', 'tracking_no', 'carrier')}
    ops, held, unchanged, accepted, reviewed = [], [], 0, [], []
    observed = datetime.fromisoformat(payload['observed_at'])
    if observed.tzinfo is None:
        raise ValueError('history_source_time_required')
    for row in payload['rows']:
        order = db.query(Order).filter_by(order_no=row['order_no']).with_for_update().one_or_none()
        if order is None:
            held.append({'order_no': row['order_no'], 'reason': 'missing_order_no_auto_create'})
            continue
        if str(order.order_date) != row['order_date']:
            held.append({'order_no': row['order_no'], 'reason': 'order_date_mismatch'})
            continue
        if order.platform != '淘宝' or not order.shop or order.shop not in payload.get('erp_shop_names', payload['shop_names']):
            held.append({'order_no': row['order_no'], 'reason': 'erp_shop_mismatch'})
            continue
        changes = {}
        prior = (order.platform_field_state or {}).get('historical_order', {})
        old_at = datetime.fromisoformat(prior['observed_at']) if prior.get('observed_at') else None
        if old_at and observed <= old_at:
            held.append({'order_no': row['order_no'], 'reason': 'stale_history_source'})
            continue
        accepted.append(order.order_no)
        for field in ('status', 'shop_received_amount', 'customer_confirmed_date', 'tracking_no', 'carrier'):
            value = row[field]
            if value is None:
                continue
            if field == 'shop_received_amount':
                value = Decimal(value)
            elif field == 'customer_confirmed_date':
                value = date.fromisoformat(value)
            old = getattr(order, field)
            if old != value:
                if reviewed_difference(order, field, value):
                    reviewed.append({'order_no':order.order_no, 'field':field,
                                     'before':str(old), 'official':str(value),
                                     'reason':'audited_basis_difference'})
                    continue
                # An explicit aftersales/status decision remains authoritative.
                # Editing gross paid/refund amounts must not freeze unrelated
                # later official completion. Financial protections stay intact.
                if (field == 'shop_received_amount' and row['order_no'] in locked) or (field == 'status' and row['order_no'] in status_locked) or row['order_no'] in extra_locks.get(field, set()):
                    held.append({'order_no': row['order_no'], 'field': field, 'reason': 'human_locked', 'before': str(old), 'official': str(value)})
                    continue
                # Preserve populated financial and logistics/date facts on
                # conflict: historical gross payout is not always net cash.
                owned = str(old) == (prior.get('values') or {}).get(field)
                if field != 'status' and old not in (None, '') and not owned:
                    held.append({'order_no': row['order_no'], 'field': field, 'reason': 'existing_value_conflict', 'before': str(old), 'official': str(value)})
                    continue
                changes[field] = {'before': str(old) if old is not None else None, 'after': str(value)}
        if changes:
            ops.append({'order_no': row['order_no'], 'changes': changes})
        else:
            unchanged += 1
    fingerprint = hashlib.sha256(json.dumps(ops, sort_keys=True).encode()).hexdigest()
    result = {'source_sha256': payload['source_sha256'], 'observed_at': payload['observed_at'],
              'rows': len(payload['rows']), 'changed_orders': len(ops), 'unchanged': unchanged,
              'held': held, 'reviewed': reviewed, 'ops': ops, 'fingerprint': fingerprint, 'applied': apply}
    if apply:
        if not expected or expected['source_sha256'] != payload['source_sha256']:
            raise ValueError('source_changed')
        if expected['fingerprint'] != fingerprint or expected['held'] != held:
            raise ValueError('preview_changed')
        for op in ops:
            order = db.query(Order).filter_by(order_no=op['order_no']).one()
            for field, change in op['changes'].items():
                value = change['after']
                if field == 'shop_received_amount':
                    value = Decimal(value)
                elif field == 'customer_confirmed_date':
                    value = date.fromisoformat(value)
                setattr(order, field, value)
                db.add(FieldChange(table_name='orders', row_pk=order.order_no, field=field,
                                   old_value=change['before'], new_value=change['after'], source='import',
                                   actor='历史官方报表核对', field_label=field,
                                   row_label='历史报表 '+payload['source_sha256'][:16]))
            state = dict(order.platform_field_state or {})
            previous = state.get('historical_order') or {}
            state['historical_order'] = {
                'source_sha256': payload['source_sha256'], 'observed_at': payload['observed_at'],
                'values': {**previous.get('values', {}), **{f: c['after'] for f,c in op['changes'].items()}},
            }
            order.platform_field_state = state
        # A newer unchanged snapshot must also prevent a later stale rollback.
        for no in accepted:
            order = db.query(Order).filter_by(order_no=no).one()
            state = dict(order.platform_field_state or {})
            state['historical_order'] = {**state.get('historical_order', {}),
                'source_sha256':payload['source_sha256'], 'observed_at':payload['observed_at']}
            order.platform_field_state = state
        db.flush()
    return result


def reconcile(payload, apply=False, expected=None):
    from sqlalchemy import text
    from app.database import SessionLocal
    with SessionLocal() as db:
        db.execute(text("SET LOCAL lock_timeout='5s'"))
        if not db.execute(text('SELECT pg_try_advisory_xact_lock(20261201,1)')).scalar():
            raise ValueError('history_sync_busy')
        result = reconcile_in_session(db, payload, apply, expected)
        if apply:
            db.commit()
        else:
            db.rollback()
        return result

