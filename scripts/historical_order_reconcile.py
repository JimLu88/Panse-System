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
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

STATUSES = {"交易成功": "signed", "交易关闭": "cancelled",
            "卖家已发货，等待买家确认": "shipped", "卖家已发货,等待买家确认": "shipped",
            "买家已付款，等待卖家发货": "paid", "买家已付款,等待卖家发货": "paid",
            "等待买家付款": "pending_payment"}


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
    ops, held, unchanged = [], [], 0
    for row in payload['rows']:
        order = db.query(Order).filter_by(order_no=row['order_no']).with_for_update().one_or_none()
        if order is None:
            held.append({'order_no': row['order_no'], 'reason': 'missing_order_no_auto_create'})
            continue
        if str(order.order_date) != row['order_date']:
            held.append({'order_no': row['order_no'], 'reason': 'order_date_mismatch'})
            continue
        if not order.shop or order.shop not in payload['shop_names']:
            held.append({'order_no': row['order_no'], 'reason': 'erp_shop_mismatch'})
            continue
        changes = {}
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
                # An explicit aftersales/status decision remains authoritative.
                # Editing gross paid/refund amounts must not freeze unrelated
                # later official completion. Financial protections stay intact.
                if (field == 'shop_received_amount' and row['order_no'] in locked) or (field == 'status' and row['order_no'] in status_locked) or row['order_no'] in extra_locks.get(field, set()):
                    held.append({'order_no': row['order_no'], 'field': field, 'reason': 'human_locked', 'before': str(old), 'official': str(value)})
                    continue
                # Preserve populated financial and logistics/date facts on
                # conflict: historical gross payout is not always net cash.
                if field != 'status' and old not in (None, ''):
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
              'held': held, 'ops': ops, 'fingerprint': fingerprint, 'applied': apply}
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


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for arg in ('file', 'shop-id', 'start', 'end', 'observed-at', 'output'):
        p.add_argument('--'+arg, required=True)
    p.add_argument('--shop-name', action='append', required=True)
    p.add_argument('--apply', action='store_true')
    a = p.parse_args()
    observed = datetime.fromisoformat(a.observed_at)
    if observed.tzinfo is None:
        raise ValueError('observed_at_timezone_required')
    raw = Path(a.file).read_bytes()
    payload = {'rows': parse(raw, a.shop_id, a.start, a.end, a.shop_name), 'shop_names': a.shop_name,
               'observed_at': a.observed_at, 'source_sha256': hashlib.sha256(raw).hexdigest()}
    out = Path(a.output)
    out.mkdir(parents=True, exist_ok=True)
    preview = out/'preview.json'
    expected = json.loads(preview.read_text(encoding='utf-8')) if a.apply else None
    if a.apply:
        with (out/'write-intent.json').open('x', encoding='utf-8') as f:
            json.dump({'source_sha256': payload['source_sha256']}, f)
    code = Path(__file__).read_text(encoding='utf-8').split('\ndef main():')[0]
    code += '\nprint(json.dumps(reconcile(json.loads('+repr(json.dumps(payload))+'),'+str(a.apply)+',json.loads('+repr(json.dumps(expected))+')),ensure_ascii=False))'
    args = [r'C:\Program Files\Git\usr\bin\ssh.exe', '-i', str(Path.home()/'.ssh/panse_nas'),
            '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=15', '-p', '2222', '15068803006@DS923plus',
            'sudo -n /var/packages/ContainerManager/target/usr/bin/docker exec -i -w /app panse-system-api-1 python -']
    r = subprocess.run(args, input=code, encoding='utf-8', capture_output=True, timeout=90)
    if r.returncode:
        raise RuntimeError(r.stderr[-2000:])
    result = json.loads(r.stdout)
    (out/('receipt.json' if a.apply else 'preview.json')).write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf-8')
    print(json.dumps({k:v for k,v in result.items() if k != 'ops'},ensure_ascii=False))


if __name__ == '__main__':
    main()
