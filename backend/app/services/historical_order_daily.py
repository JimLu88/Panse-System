"""Daily historical snapshots and resumable projections, separate from daily3.

No order/factory creation, financial routing, shipment or stock mutation here.
Each accepted report and the pending projections are committed together.
"""
import base64
import csv
import hashlib
import io
import json
import threading
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import select, text
from app.models.order import Order, OrderDetail
from app.models.field_change import FieldChange
from app.services import settings_service as settings
from app.services import historical_order_reconcile as core

CN = timezone(timedelta(hours=8))
STATE = 'historical_orders_daily_v1'
_LOCK = threading.Lock()


def load(db):
    return json.loads(settings.get(db, STATE, env_fallback=False) or '{}')


def save(db, state):
    settings.set_value(db, STATE, json.dumps(state, ensure_ascii=False, default=str))


def status(db):
    state = load(db)
    segments = list(state.get('segments',{}).values())
    return {'day':state.get('day'), 'done':bool(state.get('done')),
            'segments':len(segments), 'completed':sum('import' in s for s in segments),
            'orders':sum(s.get('import',{}).get('rows',0) for s in segments),
            'changed':sum(s.get('import',{}).get('changed_orders',0) for s in segments),
            'held':sum(len(s.get('import',{}).get('held',[])) + len(s.get('import',{}).get('children',{}).get('held',[])) for s in segments),
            'errors':[s['error'] for s in segments if s.get('error')] + [s['error'] for s in state.get('projections',{}).values() if s.get('error')],
            'updated_at':state.get('updated_at')}


def scopes(day, start):
    # One-day overlap with the daily three-month window avoids calendar/90-day gaps.
    end = day - timedelta(days=90)
    result = []
    while start <= end:
        stop = min(start + timedelta(days=89), end)
        result.append({'day': day.isoformat(), 'start': start.isoformat(), 'end': stop.isoformat(),
                       'shop_name': '畔色木作', 'shop_id': '431991266'})
        start = stop + timedelta(days=1)
    return result


def scope_key(scope):
    return hashlib.sha256(json.dumps(scope, sort_keys=True).encode()).hexdigest()


def decode_bundle(scope, result):
    if result.get('scope') != scope or result.get('key') != scope_key(scope) or result.get('status') != 'downloaded':
        raise ValueError('history_receipt_identity_mismatch')
    stamp = datetime.strptime(result['official_applied_at'], '%Y-%m-%d %H:%M:%S').replace(tzinfo=CN)
    if stamp.date() < date.fromisoformat(scope['day']) or stamp > datetime.now(CN) + timedelta(minutes=5):
        raise ValueError('history_official_time_mismatch')
    files = result['files']
    if result.get('rows') == 0 and not files:
        return None, []
    if {f['name'] for f in files} != {'_orders.csv','_items.csv'} or len(files) != 2:
        raise ValueError('history_manifest_incomplete')
    raw = {}
    for f in files:
        content = base64.b64decode(result['content'][f['name']], validate=True)
        if len(content) != f['bytes'] or hashlib.sha256(content).hexdigest() != f['sha256']:
            raise ValueError('history_file_hash_mismatch')
        raw[f['name']] = content
    rows = core.parse(raw['_orders.csv'], scope['shop_id'], scope['start'], scope['end'], [scope['shop_name']])
    if len(rows) != result['rows']:
        raise ValueError('history_row_count_mismatch')
    items = parse_items(raw['_items.csv'], rows)
    return {'rows': rows, 'shop_names': [scope['shop_name']],
            'erp_shop_names': ([scope['shop_name'], '畔色店']
                               if scope['shop_id'] == '431991266' and scope['shop_name'] == '畔色木作'
                               else [scope['shop_name']]),
            'source_sha256': hashlib.sha256(raw['_orders.csv']).hexdigest(),
            'observed_at': stamp.isoformat()}, items


def parse_items(raw, parents):
    for encoding in ('utf-8-sig','gb18030'):
        try:
            content = raw.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    else:
        raise ValueError('history_items_encoding')
    reader = csv.DictReader(io.StringIO(content))
    if not {'子订单编号','主订单编号','订单状态','订单创建时间'} <= set(reader.fieldnames or []):
        raise ValueError('history_items_schema')
    by_no = {r['order_no']:r for r in parents}
    rows, seen = [], set()
    for r in reader:
        no, sub = (r[k].strip().removeprefix("'") for k in ('主订单编号','子订单编号'))
        if no not in by_no or not sub.isdigit() or sub in seen:
            raise ValueError('history_items_identity')
        if datetime.fromisoformat(r['订单创建时间']).date().isoformat() != by_no[no]['order_date']:
            raise ValueError('history_items_date')
        if r['订单状态'] not in core.STATUSES:
            raise ValueError('history_items_status')
        rows.append({'order_no':no, 'sub_order_no':sub, 'order_date':by_no[no]['order_date'],
                     'status':core.STATUSES[r['订单状态']]})
        seen.add(sub)
    # Unpaid closed orders have no item rows in the official export.
    required = {r['order_no'] for r in parents if r['status'] in ('signed','shipped','paid')}
    if not required <= {r['order_no'] for r in rows}:
        raise ValueError('history_items_coverage')
    return rows


def reconcile_items(db, payload, items):
    from app.services.field_change_service import human_pks
    parent_locks = human_pks(db, table='orders', field='status')
    line_locks = human_pks(db, table='order_details', field='line_status')
    changed, held, accepted, reviewed = [], [], set(), []
    for row in items:
        order = db.scalar(select(Order).where(Order.order_no == row['order_no']))
        matches = list(db.scalars(select(OrderDetail).where(OrderDetail.order_no == row['order_no'],
                         OrderDetail.sub_order_no == row['sub_order_no'], OrderDetail.source == 'import').with_for_update()))
        if (not order or order.platform != '淘宝' or order.shop not in payload.get('erp_shop_names', payload['shop_names'])
                or str(order.order_date) != row['order_date'] or len(matches) != 1):
            if (order and not matches and order.platform == '淘宝'
                    and order.shop in payload.get('erp_shop_names', payload['shop_names'])
                    and str(order.order_date) == row['order_date']
                    and core.reviewed_difference(order, 'child:'+row['sub_order_no'], row['status'])):
                reviewed.append({'order_no':row['order_no'], 'sub_order_no':row['sub_order_no'],
                                 'reason':'audited_legacy_child_archived'})
                continue
            held.append({'order_no':row['order_no'],'sub_order_no':row['sub_order_no'],'reason':'missing_or_ambiguous_child'})
            continue
        line = matches[0]
        prior = (order.platform_field_state or {}).get('historical_children', {})
        master = (order.platform_field_state or {}).get('historical_order', {})
        observed = datetime.fromisoformat(payload['observed_at'])
        if ((prior.get('observed_at') and observed <= datetime.fromisoformat(prior['observed_at']))
                or (master.get('observed_at') and observed < datetime.fromisoformat(master['observed_at']))):
            held.append({'order_no':order.order_no,'sub_order_no':line.sub_order_no,'reason':'stale_child_source'})
            continue
        accepted.add(order.order_no)
        if line.line_status == row['status']:
            continue
        if order.order_no in parent_locks or str(line.id) in line_locks or line.sub_order_no in line_locks:
            held.append({'order_no':order.order_no,'sub_order_no':line.sub_order_no,'reason':'human_child_status_lock'})
            continue
        db.add(FieldChange(table_name='order_details', row_pk=str(line.id), field='line_status',
                           old_value=line.line_status, new_value=row['status'], source='import',
                           actor='历史官方宝贝报表', row_label=payload['source_sha256'][:16]))
        line.line_status = row['status']
        changed.append(order.order_no)
    for no in accepted:
        order = db.scalar(select(Order).where(Order.order_no == no))
        order.platform_field_state = {**(order.platform_field_state or {}), 'historical_children': {
            'observed_at':payload['observed_at'], 'source_sha256':payload['source_sha256']}}
    return {'changed':len(changed), 'order_nos':sorted(set(changed)), 'held':held, 'reviewed':reviewed}


def import_bundle(db, scope, result):
    payload, items = decode_bundle(scope, result)
    if payload is None:
        return {'rows':0,'ops':[],'held':[],'order_nos':[],'days':[]}
    preview = core.reconcile_in_session(db, payload)
    applied = core.reconcile_in_session(db, payload, True, preview)
    children = reconcile_items(db, payload, items)
    applied['children'] = children
    applied['order_nos'] = sorted({r['order_no'] for r in payload['rows']})
    changed = {r['order_no'] for r in applied['ops']} | set(children['order_nos'])
    applied['days'] = sorted({r['order_date'] for r in payload['rows'] if r['order_no'] in changed})
    return applied


def reconcile_payment_alerts(db, order_nos):
    from types import SimpleNamespace
    from app.models.exception import DataException
    from app.services import exception_recheck_service as check, exception_service
    closed = opened = 0
    for order in db.scalars(select(Order).where(Order.order_no.in_(order_nos))):
        evidence = SimpleNamespace(source_pk=str(order.id))
        pending = check._pending_customer_confirmation(db, evidence)
        missing = check._check_order_missing_alipay(db, evidence)
        required = 'order_payment_pending_confirmation' if pending else ('order_missing_alipay' if missing else None)
        current = list(db.scalars(select(DataException).where(DataException.source_table=='orders',
            DataException.source_pk==str(order.id), DataException.exception_type.in_(
                ['order_missing_alipay','order_payment_pending_confirmation']), DataException.status.in_(['open','ignored']))))
        for exc in current:
            if exc.status == 'open' and exc.exception_type != required:
                exc.status='resolved';exc.resolved_by='历史报表证据复核';exc.resolved_at=datetime.now(CN).isoformat();closed+=1
        if required and not any(e.exception_type==required for e in current):
            exception_service.record(db,source_table='orders',source_pk=str(order.id),exception_type=required,
                severity='info' if pending else 'warning',
                description='待客户确认收货，尚不判定缺收款' if pending else missing,
                context={'order_no':order.order_no,'source':'historical_order_daily'})
            opened+=1
    return {'opened':opened,'closed':closed}


def projections(db, run):
    from app.services import sales_rollup_service, reconciliation_service, factory_dispatch_feishu_service as factory
    from app.services import fulfillment_deadlines
    receipts = [v['import'] for v in run['segments'].values() if 'import' in v]
    days = sorted({d for r in receipts for d in r['days']})
    order_nos = {n for r in receipts for n in r['order_nos']}
    stages = run.setdefault('projections', {})
    def rollups():
        return {'days':len(days), 'rows':sum(sales_rollup_service.rollup_day(db, date.fromisoformat(d)) for d in days)}
    def finance():
        results = reconciliation_service.run_all(db, record_exceptions=True)
        return {'rules':len(results), 'payment_alerts':reconcile_payment_alerts(db,order_nos)}
    def factory_rows():
        if not factory.get_sync_settings(db)['auto_enabled']:
            return {'ok':True, 'status':'disabled'}
        return factory.sync(db, include_images=False, only_order_nos=order_nos, existing_only=True)
    for name, action in [('sales_rollup',rollups), ('reconciliation',finance),
                         ('factory_table',factory_rows), ('urgent_table',lambda:fulfillment_deadlines.refresh_reminder(db, notify=False))]:
        if stages.get(name,{}).get('done'):
            continue
        try:
            result = action()
            if result.get('ok') is False:
                raise RuntimeError(json.dumps(result.get('errors') or result.get('error'), ensure_ascii=False))
            stages[name] = {'done':True, 'result':result}
            save(db, run); db.commit()
        except Exception as exc:
            db.rollback()
            stages[name] = {'done':False, 'error':f'{type(exc).__name__}: {exc}'[:600]}
            save(db, run); db.commit()
    return all(v.get('done') for v in stages.values()) and len(stages) == 4


def _run_locked(db, day):
    from app.services import web_agent_service as agent, reconciliation_service
    run = load(db)
    # Finish yesterday's exact exports/projections before planning a new daily snapshot.
    if not run or (run.get('done') and run.get('day') != day.isoformat()):
        run = {'day':day.isoformat(), 'segments': {scope_key(s):{'scope':s} for s in scopes(day, reconciliation_service._finance_start(db))}}
        save(db, run); db.commit()
    if run.get('done'):
        return run
    for key, segment in run['segments'].items():
        if 'import' in segment:
            continue
        try:
            started = agent._post(db, '/api/orders/history/run', segment['scope'], timeout=30)
            if not started.get('ok') or not started.get('job'):
                raise RuntimeError(started.get('error') or 'history_job_not_started')
            segment['job'] = started['job']; save(db, run); db.commit()
            final = agent.wait_job(db, started['job'], timeout_s=1500)
            if final.get('status') != 'done' or not (final.get('result') or {}).get('ok'):
                raise RuntimeError((final.get('result') or {}).get('error') or final.get('error') or 'history_collect_pending')
            result = agent._get_raw(db, '/api/orders/history/result/'+key, timeout=60)
            if not result.get('ok'):
                raise RuntimeError(result.get('error') or 'history_result_unavailable')
            # The order updates and durable pending downstream work share one transaction.
            segment['import'] = import_bundle(db, segment['scope'], result)
            segment.pop('error',None)
            run['projections'] = {}
            save(db, run); db.commit()
        except Exception as exc:
            db.rollback()
            segment.pop('import',None)
            segment['error'] = f'{type(exc).__name__}: {exc}'[:600]
            save(db, run); db.commit()
            # Unknown browser work cannot be followed by another export.
            break
    linked = projections(db, run) if any('import' in v for v in run['segments'].values()) else False
    run['done'] = all('import' in v for v in run['segments'].values()) and (linked or not run['segments'])
    run['updated_at'] = datetime.now(CN).isoformat()
    save(db, run); db.commit()
    from app.services import alert_service
    held = sum(len(v.get('import',{}).get('held',[])) + len(v.get('import',{}).get('children',{}).get('held',[])) for v in run['segments'].values())
    if not run['done'] or held:
        alert_service.upsert(db, kind='historical_order_sync', dedupe_key=STATE, severity='warn',
            title='历史订单补查待核对', body=f"业务日 {run['day']}，完成分段 {sum('import' in s for s in run['segments'].values())}/{len(run['segments'])}，保护或缺失项 {held}。",
            context={'day':run['day'],'done':run['done'],'held':held}, related_url='/orders', push_notify=False)
    else:
        alert_service.resolve_by_dedupe(db, STATE)
    db.commit()
    return run


def run_daily(db, *, day=None):
    day = day or datetime.now(CN).date()
    if not _LOCK.acquire(blocking=False):
        return {'done':False,'error':'history_sync_busy'}
    connection = None
    try:
        if db.bind.dialect.name == 'postgresql':
            connection = db.bind.connect()
            if not connection.execute(text('SELECT pg_try_advisory_lock(20261201,1)')).scalar():
                return {'done':False,'error':'history_sync_busy'}
        result = _run_locked(db, day)
        if result.get('done') and result['day'] != day.isoformat():
            result = _run_locked(db, day)
        return result
    finally:
        if connection is not None:
            connection.execute(text('SELECT pg_advisory_unlock(20261201,1)'))
            connection.close()
        _LOCK.release()
