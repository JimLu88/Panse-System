"""Safe source bindings for existing business tabs; never execute legacy jobs.

Capture is performed inside the caller's repeatable-read/read-only transaction.
Only named columns are selected. Status pages expose aggregates, not credentials,
chat text, customer identity, contact details, filenames or arbitrary JSON.
Historical reconciliation/rollup results remain labelled as historical evidence.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import hashlib
import json
import re


CATALOG_TABLE_COLUMNS = {
    'ai_chat_logs': ('id', 'action_type', 'model', 'created_at'),
    'competitor_prices': ('id', 'category', 'wood', 'daily_price', 'latest_price', 'latest_fetched_at', 'fetch_status'),
    'customers': ('id', 'tier', 'total_orders', 'total_returns', 'first_order_at', 'last_order_at'),
    'data_exceptions': ('id', 'source_table', 'exception_type', 'severity', 'status', 'resolved_at', 'created_at'),
    'field_changes': ('id', 'table_name', 'field', 'source', 'created_at'),
    'import_jobs': ('id', 'entity_type', 'total_rows', 'processed_rows', 'status', 'started_at', 'completed_at', 'created_at'),
    'ai_knowledge': ('id', 'exception_type', 'model', 'usage_count', 'last_used_at', 'created_at'),
    'npd_projects': ('id', 'code', 'category', 'product_code', 'current_stage_id', 'state', 'kanban_state', 'priority', 'target_launch_date', 'percent_done', 'target_price', 'target_margin_rate', 'created_at', 'updated_at'),
    'prepay_ledgers': ('id', 'category', 'pay_no', 'order_no', 'pay_date', 'amount', 'source', 'created_at'),
    'recon_snapshots': ('id', 'snap_date', 'rule', 'ok_count', 'warning_count', 'error_count', 'total_diff_abs', 'created_at'),
    'refill_records': ('id', 'order_no', 'refill_date', 'product_code', 'sku', 'qty', 'order_amount', 'refill_cost', 'refill_freight', 'platform_fee', 'commission', 'total_cost', 'supplier_payment', 'created_at'),
    'sales_daily_rollup': ('id', 'day', 'product_code', 'sku_code', 'platform', 'order_count', 'qty', 'revenue', 'cost', 'net_profit'),
    'suppliers': ('id', 'supplier_type', 'is_active', 'created_at'),
    'delivery_notes': ('id', 'supplier_id', 'note_no', 'delivery_date', 'total_amount', 'status', 'reconciled_at', 'paid_at', 'created_at', 'alipay_flow_no'),
    'delivery_note_lines': ('id', 'delivery_note_id', 'line_no', 'unit', 'qty', 'unit_price', 'amount', 'matched_order_no'),
    'system_health_logs': ('id', 'check_name', 'status', 'duration_ms', 'created_at'),
    'scheduled_job_runs': ('id', 'job_id', 'status', 'duration_ms', 'started_at', 'completed_at'),
    'users': ('id', 'role', 'is_active'),
    'feishu_table_bindings': ('id', 'system_table', 'direction', 'enabled'),
    'feishu_sync_map': ('id', 'system_table', 'last_sync_at'),
    'taobao_listings': ('id', 'taobao_item_id', 'taobao_sku_id', 'merchant_code', 'sku_code', 'product_code', 'category_name', 'list_price', 'sku_price', 'stock', 'matched', 'shop'),
    'wood_losses': ('id', 'purchase_date', 'wood_type', 'unit', 'inbound_qty', 'used_qty', 'loss_qty', 'loss_rate_pct', 'related_product_qty'),
}
VIRTUAL_TABLES = ('catalog_business_relationship_status',)
SOURCE_TABLES = tuple(CATALOG_TABLE_COLUMNS) + VIRTUAL_TABLES
STATUS_AGGREGATE_GROUPS = {
    'system_health_logs': (('check_name', 'status'), 'created_at'),
    'scheduled_job_runs': (('job_id', 'status'), 'completed_at'),
}
STATUS_AGGREGATE_SCHEMA = 'unified-finance-status-aggregate.v1'
QUOTE_EXTRA_FIELDS = ('source', 'final_price', 'anchor', 'material_delta', 'addremove_delta', 'spec', 'custom')
RECON_RULES = ('factory_payment', 'install_fee', 'promotion', 'refill_compensation', 'inventory_value',
    'logistics_fee', 'packing_payment', 'revenue_alipay', 'operating_expense', 'purchase_payment',
    'refill_commission_payout', 'refill_express_payout', 'aftersales_payout', 'refund_reconciliation', 'ledger_check')
MONEY_FIELDS = {'amount', 'daily_price', 'latest_price', 'target_price', 'total_amount', 'unit_price',
    'total_diff_abs', 'order_amount', 'refill_cost', 'refill_freight', 'platform_fee', 'commission',
    'total_cost', 'supplier_payment', 'revenue', 'cost', 'net_profit', 'list_price', 'sku_price'}
REQUIRED_COLUMNS = {'recon_snapshots': {'id', 'snap_date', 'rule', 'ok_count', 'warning_count', 'error_count', 'total_diff_abs'},
    'prepay_ledgers': {'id', 'amount', 'pay_date'}, 'sales_daily_rollup': {'id', 'day', 'revenue', 'cost', 'net_profit'}}
for _table, _columns in CATALOG_TABLE_COLUMNS.items():
    REQUIRED_COLUMNS.setdefault(_table, {'id'}).update(MONEY_FIELDS.intersection(_columns))
REQUIRED_COLUMNS['ai_chat_logs'].update({'action_type', 'extra'})


def _jsonable(value):
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    raise ValueError('catalog_non_scalar_source')


def _cents(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        amount = Decimal(str(value))
        if not amount.is_finite():
            return None
        result = int((amount * 100).quantize(Decimal(1), rounding=ROUND_HALF_UP))
        return result if abs(result) <= 2**53 - 1 else None
    except (InvalidOperation, ValueError, TypeError):
        return None


def _status_summary_row(table, key, count, as_of):
    fields = STATUS_AGGREGATE_GROUPS[table][0]
    identity = hashlib.sha256(json.dumps(key, ensure_ascii=False).encode()).hexdigest()[:20]
    source_status = key[fields.index('status')]
    category = ('健康检查状态：' if table == 'system_health_logs' else '任务运行状态：') + source_status
    return {'id': f'{table}:summary:{identity}', 'source_id': table,
            **dict(zip(fields, key)), 'record_count': count,
            'as_of': as_of, 'status': 'source_summary',
            'source_status': source_status, 'category': category}


def _capture_status_aggregate(db, table):
    """Full-history SQL grouping; no raw history is loaded or deleted."""
    from sqlalchemy import func, select
    name = table.name
    groups, date_field = STATUS_AGGREGATE_GROUPS[name]
    required = {'id', date_field, *groups}
    missing = required - set(table.c.keys())
    if missing:
        raise ValueError('catalog_source_schema_missing:' + name + ':' + ','.join(sorted(missing)))
    columns = [table.c[field] for field in groups]
    query = select(*columns, func.count().label('_count'),
                   func.max(table.c[date_field]).label('_as_of')).group_by(*columns)
    combined = {}
    for row in db.execute(query).mappings():
        # Match _summary's normalization, including a real "未登记" group
        # coinciding with NULL. Database NULL grouping alone is not equivalent.
        key = tuple(str(row[field]) if row[field] is not None else '未登记' for field in groups)
        previous = combined.setdefault(key, {'count': 0, 'dates': []})
        previous['count'] += row['_count']
        if row['_as_of']:
            previous['dates'].append(str(_jsonable(row['_as_of'])))
    rows = [_status_summary_row(name, key, value['count'], max(value['dates']) if value['dates'] else None)
            for key, value in sorted(combined.items())]
    coverage = db.execute(select(func.count().label('total_count'),
        func.min(table.c.id).label('first_id'), func.max(table.c.id).label('last_id'),
        func.min(table.c[date_field]).label('first_at'),
        func.max(table.c[date_field]).label('last_at'))).mappings().one()
    latest_columns = [table.c[field] for field in CATALOG_TABLE_COLUMNS[name] if field in table.c]
    latest = db.execute(select(*latest_columns).order_by(table.c.id.desc()).limit(1)).mappings().first()
    evidence = {'schema': STATUS_AGGREGATE_SCHEMA, 'source_table': name,
        'mode': 'all_history_sql_grouped', 'group_fields': list(groups),
        'date_field': date_field, 'detail_rows_captured': 0,
        'detail_location': 'original_erp_table', 'truncated': False,
        'coverage': {key: _jsonable(value) for key, value in coverage.items()},
        'latest_record_by_id': {key: _jsonable(value) for key, value in latest.items()} if latest else None,
        'rows': rows}
    if sum(row['record_count'] for row in rows) != coverage['total_count']:
        raise ValueError('catalog_status_aggregate_count_mismatch:' + name)
    return evidence


def status_aggregates(snapshot):
    """Validate a frozen aggregate without mistaking it for captured detail."""
    aggregates = snapshot.get('catalog_status_aggregates', {})
    if not isinstance(aggregates, dict) or set(aggregates) - STATUS_AGGREGATE_GROUPS.keys():
        raise ValueError('invalid_catalog_status_aggregate_tables')
    for name, evidence in aggregates.items():
        groups, date_field = STATUS_AGGREGATE_GROUPS[name]
        if name in snapshot.get('tables', {}):
            raise ValueError('catalog_status_aggregate_detail_overlap:' + name)
        if (not isinstance(evidence, dict) or set(evidence) != {
                    'schema', 'source_table', 'mode', 'group_fields', 'date_field', 'detail_rows_captured',
                    'detail_location', 'truncated', 'coverage', 'latest_record_by_id', 'rows'}
                or evidence.get('schema') != STATUS_AGGREGATE_SCHEMA
                or evidence.get('source_table') != name or evidence.get('group_fields') != list(groups)
                or evidence.get('date_field') != date_field
                or evidence.get('mode') != 'all_history_sql_grouped'
                or type(evidence.get('detail_rows_captured')) is not int
                or evidence.get('detail_rows_captured') != 0 or evidence.get('truncated') is not False
                or evidence.get('detail_location') != 'original_erp_table'):
            raise ValueError('invalid_catalog_status_aggregate:' + name)
        coverage, rows = evidence.get('coverage'), evidence.get('rows')
        if (not isinstance(coverage, dict) or set(coverage) != {'total_count', 'first_id', 'last_id', 'first_at', 'last_at'}
                or type(coverage.get('total_count')) is not int
                or coverage['total_count'] < 0 or not isinstance(rows, list)):
            raise ValueError('invalid_catalog_status_aggregate_coverage:' + name)
        def parsed_date(value):
            if value is None:
                return None
            if not isinstance(value, str) or not value:
                raise ValueError('invalid_catalog_status_aggregate_date:' + name)
            try:
                parsed = datetime.fromisoformat(value)
            except ValueError:
                raise ValueError('invalid_catalog_status_aggregate_date:' + name) from None
            return (parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)

        first_at, last_at = parsed_date(coverage['first_at']), parsed_date(coverage['last_at'])
        if ((first_at is None) != (last_at is None)
                or first_at is not None and first_at > last_at):
            raise ValueError('invalid_catalog_status_aggregate_date_range:' + name)
        def within_dates(value):
            parsed = parsed_date(value)
            if parsed is not None and (first_at is None or not first_at <= parsed <= last_at):
                raise ValueError('invalid_catalog_status_aggregate_date_range:' + name)
            return parsed

        seen = set()
        group_dates = []
        rows_by_id = {}
        for row in rows:
            if (not isinstance(row, dict) or set(row) != {'id', 'source_id', *groups, 'record_count', 'as_of', 'source_status', 'category'}
                    or row.get('source_id') != name or row.get('status') != 'source_summary'
                    or not isinstance(row.get('id'), str)
                    or re.fullmatch(re.escape(name) + r':summary:[0-9a-f]{20}', row['id']) is None
                    or any(not isinstance(row.get(field), str) for field in groups)
                    or not isinstance(row.get('source_status'), str) or not isinstance(row.get('category'), str)
                    or row['id'] in seen or type(row.get('record_count')) is not int or row['record_count'] <= 0):
                raise ValueError('invalid_catalog_status_aggregate_row:' + name)
            key = tuple(row['source_status'] if field == 'status' else row[field] for field in groups)
            if row != _status_summary_row(name, key, row['record_count'], row['as_of']):
                raise ValueError('invalid_catalog_status_aggregate_group_identity:' + name)
            seen.add(row['id'])
            row_date = within_dates(row['as_of'])
            if row_date is not None:
                group_dates.append(row_date)
            rows_by_id[row['id']] = row
        if sum(row['record_count'] for row in rows) != coverage['total_count']:
            raise ValueError('catalog_status_aggregate_count_mismatch:' + name)
        latest = evidence.get('latest_record_by_id')
        if coverage['total_count']:
            if (not isinstance(latest, dict) or set(latest) - set(CATALOG_TABLE_COLUMNS[name])
                    or not {'id', *groups, date_field}.issubset(latest)
                    or type(coverage['first_id']) is not int or type(coverage['last_id']) is not int
                    or coverage['first_id'] > coverage['last_id']
                    or coverage['total_count'] > coverage['last_id'] - coverage['first_id'] + 1
                    or type(latest.get('id')) is not int or latest['id'] != coverage['last_id']
                    or any(latest.get(field) is not None and not isinstance(latest[field], str) for field in groups)
                    or latest.get('duration_ms') is not None and type(latest['duration_ms']) is not int):
                raise ValueError('invalid_catalog_status_aggregate_latest:' + name)
            for field, value in latest.items():
                if field.endswith('_at'):
                    parsed_date(value)
            latest_at = within_dates(latest[date_field])
            latest_key = tuple(str(latest[field]) if latest[field] is not None else '未登记' for field in groups)
            latest_group = rows_by_id.get(_status_summary_row(name, latest_key, 1, None)['id'])
            if (latest_group is None or latest_at is not None
                    and (parsed_date(latest_group['as_of']) is None or latest_at > parsed_date(latest_group['as_of']))):
                raise ValueError('invalid_catalog_status_aggregate_latest_group:' + name)
            if latest_group['record_count'] == 1 and latest_at != parsed_date(latest_group['as_of']):
                raise ValueError('invalid_catalog_status_aggregate_latest_singleton:' + name)
            if (max(group_dates) if group_dates else None) != last_at:
                raise ValueError('invalid_catalog_status_aggregate_date_max:' + name)
        elif rows or latest is not None or any(coverage.get(key) is not None for key in ('first_id', 'last_id', 'first_at', 'last_at')):
            raise ValueError('invalid_catalog_status_aggregate_empty:' + name)
    return aggregates


def catalog_record_counts(snapshot):
    counts = {name: len(rows) for name, rows in snapshot.get('tables', {}).items()}
    counts.update({name: data['coverage']['total_count'] for name, data in status_aggregates(snapshot).items()})
    return counts


def capture_catalog_tables(db, *, status_evidence=None):
    """Return whitelisted table snapshots without opening a second transaction.

    Missing tables are omitted, so their absence is distinguishable from [] in
    build_catalog_sources. Schema drift in identity/accounting columns raises.
    Runtime callers supply status_evidence: the two pure operational log tables
    are omitted from raw output and retained there as full-history aggregates.
    Default raw mode remains available for historical replay/equivalence checks.
    """
    from sqlalchemy import MetaData, Table, and_, case, func, inspect, select, text
    if db.new or db.dirty or db.deleted:
        raise ValueError('catalog_source_requires_clean_session')
    if db.get_bind().dialect.name == 'postgresql':
        if not db.in_transaction():
            raise ValueError('catalog_source_requires_existing_readonly_snapshot')
        isolation = db.execute(text('SHOW transaction_isolation')).scalar_one()
        readonly = db.execute(text('SHOW transaction_read_only')).scalar_one()
        if isolation not in ('repeatable read', 'serializable') or readonly != 'on':
            raise ValueError('catalog_source_requires_existing_readonly_snapshot')
    captured = {}
    with db.no_autoflush:
        connection = db.connection()
        inspector = inspect(connection)
        available = set(inspector.get_table_names())
        metadata = MetaData()
        for name, names in CATALOG_TABLE_COLUMNS.items():
            if name not in available:
                continue
            table = Table(name, metadata, autoload_with=connection, resolve_fks=False)
            missing = REQUIRED_COLUMNS.get(name, {'id'}) - set(table.c.keys())
            if missing:
                raise ValueError('catalog_source_schema_missing:' + name + ':' + ','.join(sorted(missing)))
            if status_evidence is not None and name in STATUS_AGGREGATE_GROUPS:
                status_evidence[name] = _capture_status_aggregate(db, table)
                continue
            columns = [table.c[key] for key in names if key in table.c]
            if name == 'ai_chat_logs' and 'extra' in table.c:
                # Read named scalar leaves only, never prompts or arbitrary extra.
                for key in QUOTE_EXTRA_FIELDS:
                    leaf = table.c.extra[key]
                    if connection.dialect.name == 'sqlite':
                        kind = func.json_type(table.c.extra, '$."' + key + '"')
                        allowed_types = ('text',) if key == 'source' else ('integer', 'real', 'text')
                    elif connection.dialect.name == 'postgresql':
                        kind = (func.jsonb_typeof if table.c.extra.type.__class__.__name__ == 'JSONB' else func.json_typeof)(leaf)
                        allowed_types = ('string',) if key == 'source' else ('number', 'string')
                    else:
                        raise ValueError('catalog_quote_json_dialect_unsupported')
                    columns.append(case((and_(table.c.action_type == 'custom_quote', kind.in_(allowed_types)),
                                         leaf), else_=None).label('quote_' + key))
            query = select(*columns).order_by(table.c.id)
            captured[name] = []
            for row in db.execute(query).mappings():
                safe_row = {}
                for key, value in row.items():
                    if key.startswith('quote_'):
                        if key == 'quote_source':
                            value = value if isinstance(value, str) and re.fullmatch(r'[a-zA-Z0-9_-]{1,60}', value) else None
                        elif _cents(value) is None:
                            value = None
                    safe_row[key] = _jsonable(value)
                captured[name].append(safe_row)
    from app.services import business_relationship_catalog as relationships
    captured['catalog_business_relationship_status'] = [{
        'id': 'catalog', 'version': relationships.VERSION,
        'domain_count': len(relationships.DOMAINS), 'node_count': len(relationships.NODES),
        'edge_count': len(relationships.EDGES), 'flow_count': len(relationships.FLOWS),
        'runtime_verified': False,
    }]
    return captured


def _safe_rows(table, rows):
    allowed = set(CATALOG_TABLE_COLUMNS.get(table, ()))
    if table == 'ai_chat_logs':
        allowed.update('quote_' + key for key in QUOTE_EXTRA_FIELDS)
    if table == 'catalog_business_relationship_status':
        allowed = {'id', 'version', 'domain_count', 'node_count', 'edge_count', 'flow_count', 'runtime_verified'}
    output = []
    for raw in rows:
        row = {}
        for key in allowed & raw.keys():
            value = raw[key]
            if isinstance(value, (list, dict)):
                continue
            if key in MONEY_FIELDS or key.startswith('quote_') and key != 'quote_source':
                row[key + '_cents'] = _cents(value)
            elif key == 'quote_source':
                if isinstance(value, str) and re.fullmatch(r'[a-zA-Z0-9_-]{1,60}', value):
                    row[key] = value
            else:
                row[key] = _jsonable(value)
        identity = row.get('id')
        if identity is None:
            raise ValueError('catalog_source_identity_missing:' + table)
        row['source_id'] = f'{table}:{identity}'
        row['id'] = row['source_id']
        output.append(row)
    return output


def _summary(table, rows, group_fields=()):
    groups = defaultdict(list)
    for row in rows:
        key = tuple(str(row.get(field) if row.get(field) is not None else '未登记') for field in group_fields)
        groups[key].append(row)
    result = []
    for key, values in sorted(groups.items()):
        dates = [str(r[field]) for r in values for field in ('created_at', 'completed_at', 'last_sync_at', 'last_used_at', 'last_order_at') if r.get(field)]
        if table in STATUS_AGGREGATE_GROUPS and tuple(group_fields) == STATUS_AGGREGATE_GROUPS[table][0]:
            result.append(_status_summary_row(table, key, len(values), max(dates) if dates else None))
            continue
        identity = hashlib.sha256(json.dumps(key, ensure_ascii=False).encode()).hexdigest()[:20]
        result.append({'id': f'{table}:summary:{identity}', 'source_id': table,
            **dict(zip(group_fields, key)), 'record_count': len(values),
            'as_of': max(dates) if dates else None, 'status': 'source_summary'})
    return result


def build_catalog_sources(db=None, snapshot=None):
    """Build source envelopes. db, if supplied, must be the same source session.

    Pure frozen reconstruction is the normal call path. This does not claim that
    a source preview is a newly calculated/verified finance or forecasting result.
    """
    if snapshot is None or not snapshot.get('source_version') or not snapshot.get('as_of'):
        raise ValueError('catalog_snapshot_identity_required')
    tables = dict(snapshot.get('tables', {}))
    aggregate_data = dict(status_aggregates(snapshot))
    if db is not None:
        fresh_aggregates = {}
        tables.update(capture_catalog_tables(db, status_evidence=fresh_aggregates))
        for name in fresh_aggregates:
            tables.pop(name, None)
        aggregate_data.update(fresh_aggregates)
    safe = {name: _safe_rows(name, rows) for name, rows in tables.items()
            if name in CATALOG_TABLE_COLUMNS or name in VIRTUAL_TABLES}
    output = {}

    def put(name, required, rows, *, financial='source_only_not_reconciled', message=None):
        missing = [table for table in required if table not in tables and table not in aggregate_data]
        status = 'source_missing' if missing else ('connected' if rows else 'connected_empty')
        output['source__' + name] = {'status': status, 'rows': rows, 'total': len(rows),
            'source_table': '+'.join(required), 'source_tables': list(required), 'missing_tables': missing,
            'source_version': snapshot['source_version'], 'as_of': snapshot['as_of'],
            'financial_status': financial,
            'message': ('本批缺少实际来源表：' + '、'.join(missing) + '；未当作零记录。') if missing else
                       (message or ('只读源资料，未表示已核平。' if rows else '已读取实际来源表，本批确无记录；不表示已核平。'))}
        evidence = {table: {key: value for key, value in aggregate_data[table].items() if key != 'rows'}
                    for table in required if table in aggregate_data}
        if evidence:
            output['source__' + name]['aggregate_evidence'] = evidence
            output['source__' + name]['message'] += ' 运行日志使用全历史SQL分组计数，未截取；逐条明细仍保留在原ERP，本快照未复制明细。'

    raw_bindings = {'competitor_prices': 'competitor_prices', 'npd_projects': 'npd_projects',
        'prepay_ledger': 'prepay_ledgers', 'refill_records': 'refill_records',
        'taobao_listings': 'taobao_listings', 'wood_losses': 'wood_losses'}
    for name, table in raw_bindings.items():
        put(name, [table], safe.get(table, []))
    put('sales_daily_rollup', ['sales_daily_rollup'], safe.get('sales_daily_rollup', []),
        financial='historical_rollup_not_current_profit', message='既有销售汇总来源，含原程序历史金额；未作为本批统一利润重复计入。')
    put('supplier_deliveries', ['delivery_notes', 'delivery_note_lines'],
        safe.get('delivery_notes', []) + safe.get('delivery_note_lines', []))
    quote_rows = [r for r in safe.get('ai_chat_logs', []) if r.get('action_type') == 'custom_quote']
    put('custom_quote_logs', ['ai_chat_logs'], quote_rows, financial='quote_history_not_order_cost',
        message='只读历史报价记录与安全金额字段；不含对话内容，不作为订单实际成本。')

    summaries = {
        'ai_status': ('ai_chat_logs', ('action_type', 'model')),
        'customer_status': ('customers', ('tier',)),
        'data_exceptions': ('data_exceptions', ('source_table', 'exception_type', 'severity', 'status')),
        'field_changes': ('field_changes', ('table_name', 'field', 'source')),
        'import_jobs': ('import_jobs', ('entity_type', 'status')),
        'knowledge_status': ('ai_knowledge', ('exception_type', 'model')),
    }
    for name, (table, groups) in summaries.items():
        put(name, [table], _summary(table, safe.get(table, []), groups), financial='non_financial_status_only',
            message='实际来源记录的状态汇总；不含正文、联系人或凭据，不计入利润。')
    put('feishu_status', ['feishu_table_bindings', 'feishu_sync_map'],
        _summary('feishu_table_bindings', safe.get('feishu_table_bindings', []), ('system_table', 'direction', 'enabled')) +
        _summary('feishu_sync_map', safe.get('feishu_sync_map', []), ('system_table',)),
        financial='non_financial_status_only', message='本批数据库绑定及历史同步状态；不含凭据，不代表飞书当前登录或本批发送成功。')
    def status_rows(name):
        return aggregate_data[name]['rows'] if name in aggregate_data else _summary(
            name, safe.get(name, []), STATUS_AGGREGATE_GROUPS[name][0])

    job_summaries = status_rows('scheduled_job_runs')
    put('system_status', ['users', 'system_health_logs', 'scheduled_job_runs'],
        _summary('users', safe.get('users', []), ('role', 'is_active')) +
        status_rows('system_health_logs') + job_summaries,
        financial='non_financial_status_only', message='数据库中的角色、健康检查和任务状态汇总；未读取用户身份或凭据。')
    agent_runs = [row for row in job_summaries
                  if any(word in str(row.get('job_id', '')) for word in ('web_agent', 'alipay', 'taobao', 'ingest'))]
    put('web_agent_status', ['scheduled_job_runs'], agent_runs,
        financial='non_financial_status_only', message='自动取数的历史任务状态；未唤醒代理、未联网检查登录、未启动新取数。')
    put('business_relationship_status', ['catalog_business_relationship_status'], safe.get('catalog_business_relationship_status', []),
        financial='non_financial_status_only', message='当前程序关系目录的实际数量；不代表所有关系已完成运行验收。')

    catalogue = [{'id': 'table:' + name, 'source_id': name, 'record_count': count,
                  'status': ('aggregated_empty' if not count else 'aggregated') if name in aggregate_data else
                            ('captured_empty' if not count else 'captured'),
                  **({'capture_mode': 'all_history_sql_grouped', 'detail_rows_captured': 0,
                      'detail_location': 'original_erp_table'} if name in aggregate_data else {})}
                 for name, count in sorted(catalog_record_counts(
                     {'tables': tables, 'catalog_status_aggregates': aggregate_data}).items()) if name not in VIRTUAL_TABLES]
    put('data_catalog_status', [], catalogue, financial='non_financial_status_only',
        message='本批已读取的数据表目录与记录数；未展示任意数据列或凭据。')
    put('export_status', [], catalogue, financial='non_financial_status_only',
        message='导出页即时生成文件；这里列出本批可核对来源及数量，不代表执行或完成了文件导出。')

    for name, required, explanation in (
        ('forecast_results', ['orders', 'order_details', 'products', 'sales_daily_rollup'],
         '销售预测为指定日期的即时计算，无独立持久结果表；这里只接入实际输入，不冒充已完成预测。'),
        ('producibility_results', ['bom_lines', 'part_inventory', 'product_inventory', 'materials'],
         '可生产性需要选定SKU及目标数量，无全局持久结果表；这里只接入实际输入，不把缺少选择当作0件。'),
    ):
        inputs = [{'id': name + ':' + table, 'source_id': table, 'record_count': len(tables[table]), 'status': 'source_input'}
                  for table in required if table in tables]
        put(name, required, inputs, financial='source_inputs_only', message=explanation)

    history = safe.get('recon_snapshots', [])
    history_message = '原程序保存的历史对账快照；日期见snap_date。本批未调用旧对账执行器，不代表本批已核平。'
    put('recon_snapshots', ['recon_snapshots'], history, financial='historical_reconciliation_only', message=history_message)
    for rule in RECON_RULES:
        rows = [r for r in history if r.get('rule') == rule]
        put('reconciliation__' + rule, ['recon_snapshots'], rows,
            financial='historical_reconciliation_only',
            message=history_message if rows else '已读取历史快照表，该规则没有已保存快照；本批未运行旧对账，不代表0差异或已核平。')
    return output
