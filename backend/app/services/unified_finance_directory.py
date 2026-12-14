"""Pure readable directory/foundation projections; no remote or accounting writes.

Formula-owned foundation/calculation rows are deliberately left to their single
owner. Hidden columns are a view preference, never an edit-permission boundary.
"""
from __future__ import annotations

from copy import deepcopy
from decimal import Decimal
import json
import re

from app.services import unified_finance_projection as projection
from app.services.unified_finance_catalog import get_catalog
from app.services.unified_finance_schema import physical_specs


FORMULA_OWNED = {f'calculation_{i:02d}' for i in range(1, 16)} | {
    'foundation_04', 'foundation_06', 'foundation_12', 'foundation_13', 'foundation_14', 'foundation_19', 'foundation_20', 'foundation_21', 'foundation_25'}
from app.services.unified_finance_cost_tables import TABLES as COST_TABLES
FORMULA_OWNED.update(COST_TABLES)
DIRECTORY_FIELDS = [
    {'field_name': '内容/订单', 'type': 1}, {'field_name': '分类', 'type': 1},
    {'field_name': '表格链接', 'type': 15}, {'field_name': '记录数', 'type': 2},
    {'field_name': '处理结果', 'type': 1}, {'field_name': '日期', 'type': 1},
    *[{'field_name': name, 'type': 1} for name in ('记录编号', '批次', '来源编号', '详情')],
]
DATE_KEYS = ('date', 'month', 'event_date', 'day', 'snap_date', 'pay_date', 'delivery_date',
             'refill_date', 'order_date', 'transaction_time', 'payment_date', 'purchase_date',
             'record_date', 'bill_date', 'effective_on', 'as_of', 'created_at')
AMOUNT_KEYS = ('amount_cents', 'cost_cents', 'remaining_cash_cents', 'balance_cents',
               'outstanding_cents', 'gross_cents', 'total_amount_cents', 'order_amount_cents',
               'bill_cents', 'remaining_cents', 'expected_cents', 'available_cents',
               'quote_final_price_cents', 'daily_price_cents', 'target_price_cents',
               'unit_price_cents', 'total_diff_abs_cents')
CATEGORIES = {**projection.CATEGORIES, 'install': '安装', 'platform': '平台费用',
              'fixed_cost': '固定费用', 'outsourcing': '人工费用', 'refund': '退款',
              'refill_commission': '补单佣金', 'refill_express': '补单快递'}
SOURCE_LABELS = {'source_missing': '来源表缺失', 'not_connected': '尚未接入',
                 'connected_empty': '已读取，确无记录', 'connected': '已读取来源'}


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False, default=str)


def split_long_details(rows):
    """Keep complete detail text on the same business row, without duplicating money.

    4,000 Unicode code points occupy at most 16KB in UTF-8 (8K UTF-16 units).
    Continuations are managed, hidden text columns and participate in readback.
    """
    names=set()
    for row in rows:
        detail=row.get('详情')
        if not isinstance(detail,str) or len(detail)<=4000:
            continue
        chunks=[detail[i:i+4000] for i in range(0,len(detail),4000)]
        if len(chunks)>200:
            raise ValueError('detail_continuation_field_budget_exceeded')
        for index,chunk in enumerate(chunks[1:],2):
            name=f'详情续{index:03d}'
            if name in row:
                raise ValueError('detail_continuation_field_collision')
            row[name]=chunk;names.add(name)
        row['详情']=chunks[0]
    return names


def _status_row(table_key, name, message, batch_id, *, status='source_missing', detail=None):
    return {'内容/订单': name, '日期': '', '分类': '资料状态', '处理结果': message,
            '记录编号': f'{batch_id}:{table_key}:status', '批次': str(batch_id),
            '来源编号': 'status', '你的备注': '', '详情': _json({'status': status, **(detail or {})})}


def _fields(row, table_key, batch_id, *, source_label='', identity=None):
    ident = str(identity if identity is not None else row.get('id', row.get('source_id', row.get('order_id', ''))))
    if not ident:
        raise ValueError('directory_source_identity_missing:' + table_key)
    title = next((str(row[k]) for k in ('title', 'item', 'name', 'order_no', 'order_id',
                 'related_order_id', 'product_code', 'sku_code', 'material_code', 'message', 'account_id')
                  if row.get(k) is not None and row.get(k) != ''), ident)
    if 'record_count' in row:
        label = ' / '.join(str(row[k]) for k in ('system_table', 'table_name', 'role', 'tier',
                           'action_type', 'job_id', 'check_name') if row.get(k))
        title = f'{label or source_label or ident}：{row["record_count"]} 条'
    category = str(row.get('category') or row.get('source_category') or '')
    output = {'内容/订单': title, '日期': next((str(row[k]) for k in DATE_KEYS if row.get(k)), ''),
              '分类': CATEGORIES.get(category, category), '处理结果': source_label or str(row.get('treatment') or row.get('status') or ''),
              '记录编号': f'{batch_id}:{table_key}:{ident}', '批次': str(batch_id),
              '来源编号': ident, '你的备注': '', '详情': _json(row)}
    if row.get('action'):
        output['处理结果'] = str(row['action'])
    for key in AMOUNT_KEYS:
        if key in row:
            value = row[key]
            if type(value) is int and abs(value) <= 2**53 - 1:
                output['金额'] = float(Decimal(value) / 100)
            else:
                output['处理结果'] = '金额待核；' + output['处理结果']
            break
    return output


def project_table(spec, snapshot, result, batch_id):
    """Project a result tab without replacing unknown amounts with another field."""
    if spec.get('dataset') == 'months':
        return projection.project(spec, snapshot, result, batch_id)
    rows = projection.rows_for(spec, snapshot, result)
    dataset = spec.get('dataset') or spec['table_key']
    source = snapshot.get('source_datasets', {}).get(dataset, {})
    message = source.get('message', '只读来源资料，未表示已核平。') if dataset.startswith('source__') else ''
    if not rows and dataset.startswith('source__'):
        return [_status_row(dataset, spec['name'], message, batch_id,
                           status=source.get('status', 'not_connected'), detail={k: v for k, v in source.items() if k != 'rows'})]
    output=[_fields(row, dataset, batch_id, source_label=message, identity=row.get('id', row.get('month', index)))
            for index, row in enumerate(rows)]
    if dataset == 'source__sales_daily_rollup':
        for source_row, display in zip(rows, output):
            if source_row.get('sku_code') == '__MULTI_UNALLOCATED__':
                display['处理结果']='组合商品金额行，件数另记。汇总销售时必须保留本行，不得按件数筛除。'
            elif source_row.get('qty') and str(source_row.get('revenue')) in ('0','0.0','0.00'):
                display['处理结果']='件数行，销售金额为零。核对同日组合金额，不重复补收入。'
    notes={(r.get('table_key'),str(r.get('row_id'))):r for r in snapshot.get('normalized',{}).get('note_resolutions',[])}
    for row in output:
        note=notes.get((dataset,row['来源编号']))
        if not note:
            continue
        parts=[row.get('处理结果',''),str(note.get('reason') or ''),str(note.get('action') or '')]
        if note.get('note_origin')=='erp':
            parts.append('ERP补充说明：'+str(note.get('note_text') or ''))
        row['处理结果']='；'.join(part for part in parts if part)
    return output


def display_plan(spec, field_names):
    """Desired view columns only. Caller separately enforces edit permissions."""
    names = list(dict.fromkeys(field_names))
    directory = spec.get('key', spec.get('table_key', '')).endswith('_directory')
    monthly = spec.get('dataset') == 'months'
    desired = (['内容/订单', '分类', '表格链接', '记录数', '处理结果', '日期'] if directory else
               ['月份', '收入', '订单成本', '期间费用', '房租', '常规核算利润', '未备注待核支出', '最保守利润', '利润', '待核异常笔数'] if monthly else
               ['内容/订单', '日期', '金额', '分类', '处理结果'])
    if spec.get('key',spec.get('table_key'))=='control_07':
        desired=['内容/订单','分类','计算方式','处理结果']
    editable = bool(spec.get('allowed_note') and not spec.get('read_only'))
    if editable:
        desired.append('你的备注')
    visible = [name for name in desired if name in names]
    primary = '月份' if monthly else '内容/订单'
    return {'primary_field': primary, 'visible_fields': visible,
            'hidden_fields': [name for name in names if name not in visible],
            'editable_fields': ['你的备注'] if editable and '你的备注' in names else [],
            'requires_permission_enforcement': editable}


def _normalized(snapshot, names):
    n = snapshot.get('normalized', {})
    missing = [name for name in names if name not in n]
    rows = [(name, deepcopy(row)) for name in names for row in n.get(name, [])]
    return rows, missing


def _sources(snapshot, names):
    sources = snapshot.get('source_datasets', {})
    rows, missing = [], []
    for name in names:
        source = sources.get('source__' + name)
        if not isinstance(source, dict) or source.get('status') in ('not_connected', 'source_missing'):
            missing.append(name)
        rows.extend((name, deepcopy(row)) for row in (source or {}).get('rows', []))
    return rows, missing


FOUNDATION_BINDINGS = {
    'foundation_02': ('normalized', ('cash_events',)),
    'foundation_03': ('normalized', ('balance_sources',)),
    'foundation_05': ('source', ('order_details',)),
    'foundation_07': ('source', ('part_returns', 'after_sales')),
    'foundation_08': ('normalized', ('receivables',)),
    'foundation_09': ('normalized', ('purchase_headers',)),
    'foundation_10': ('normalized', ('purchase_lines',)),
    'foundation_11': ('normalized', ('payments',)),
    'foundation_15': ('normalized', ('fixed_expenses',)),
    'foundation_16': ('source', ('staff_salaries',)),
    'foundation_17': ('normalized', ('price_snapshots',)),
    'foundation_18': ('source', ('bom_lines', 'materials', 'material_price_history')),
    'foundation_22': ('normalized', ('payables',)),
    'foundation_23': ('normalized', ('manual_decisions',)),
    'foundation_24': ('normalized', ('classification_rules',)),
    'control_05': ('normalized', ('allocations', 'actual_cost_evidence', 'manual_decisions')),
}


def _statistics_description(document):
    label=('交易统计已对上' if document.get('ok') else '交易统计有差异')+'；账户资金另行核对。'
    original=document['controls']; measured=document['measured']
    money=lambda v: str(Decimal(v)/100) if type(v) is int else '待补'
    return (label+' 原件/重算收入 '+money(original.get('income_cents'))+'/'+money(measured.get('income_cents'))
        +'，支出 '+money(original.get('expense_cents'))+'/'+money(measured.get('expense_cents'))
        +'；'+document['statistics_formula'])


def transaction_statistics_results(snapshot):
    """The same frozen document controls as Feishu; never new cash or cost."""
    documents=(snapshot.get('account_control_evidence') or {}).get('documents',[])
    return [{'id':'statistics:'+str(d.get('archive_id') or d['sha256']),
        'name':str(d.get('filename') or d['sha256']), 'category':'交易统计原件',
        'date':str(d.get('controls',{}).get('coverage_end') or '')[:10],
        'treatment':_statistics_description(d), 'original_controls':deepcopy(d['controls']),
        'recomputed_controls':deepcopy(d['measured']), 'issues':deepcopy(d.get('issues',[])),
        'original_sha256':d['sha256'],'statistics_verified':d.get('ok') is True,
        'cash_verified':False}
        for d in documents if d.get('basis')=='transaction_statistics']


def foundation_rows(snapshot, result, batch_id, *, publication=None, catalog=None):
    """Return 23 non-formula-owned support tables, including honest state rows.

No generic raw-table dumping: rows come from sanitized source envelopes or the
normalizer. Publication is supplied evidence, never inferred from can_publish.
"""
    catalog = catalog or get_catalog()
    specs = {s['table_key']: s for s in catalog['support_tables']}
    output = {}
    for key, (kind, names) in FOUNDATION_BINDINGS.items():
        source_rows, missing = (_normalized if kind == 'normalized' else _sources)(snapshot, names)
        if key == 'foundation_02' and 'cash_treatment' in result.get('datasets', {}):
            source_rows = [('cash_treatment', row) for row in result['datasets']['cash_treatment']]
            missing = []
        if key == 'foundation_08':
            # Actual observed settlement fees only; never show expected revenue
            # or a rate estimate under the heading "platform fee facts".
            source_rows = [(name, {**row, 'amount_cents': row.get('settlement_fee_cents')})
                           for name, row in source_rows]
        rows = []
        for index, (name, row) in enumerate(source_rows):
            identity = str(row.get('id') or row.get('source_id') or row.get('order_id') or index)
            label = '真实来源资料；不在本表重复计入利润。'
            if key in {'foundation_02', 'foundation_24'}:
                label = str(row.get('treatment') or label)
            if key == 'foundation_08':
                label = '实际结算扣费依据；缺少凭证时金额待核，未将费率预估当作实扣。'
            if key == 'foundation_07':
                label = '退货相关来源；售后登记本身不等于已验收入库。'
            projected = _fields(row, key, batch_id, source_label=label, identity=name + ':' + identity)
            if key == 'foundation_24':
                projected['内容/订单'] = row.get('name', identity)
            rows.append(projected)
        if missing or not rows:
            message = ('缺少实际来源：' + '、'.join(missing) + '；未按零计算。') if missing else '实际来源已读取，本批没有对应记录。'
            rows.append(_status_row(key, specs[key]['name'], message, batch_id,
                status='source_missing' if missing else 'connected_empty', detail={'sources': list(names), 'missing': missing}))
        output[key] = rows
    from app.services.unified_finance_source_catalog import status_aggregates
    aggregates = status_aggregates(snapshot)
    output['foundation_01'] = []
    for name, count in sorted(snapshot.get('source_counts', {}).items()):
        row = {'id': name, 'record_count': count, 'source_version': snapshot.get('source_version'),
               'status': 'captured'}
        label = '本批数据库取数覆盖；原始文件全量覆盖须另有导出回执。'
        if name in aggregates:
            evidence = aggregates[name]
            row.update(status='aggregated' if count else 'aggregated_empty',
                       capture_mode=evidence['mode'], detail_rows_captured=0,
                       detail_location=evidence['detail_location'], coverage=evidence['coverage'])
            label = '运行日志按全历史汇总计数；本批未复制逐条日志，明细保留在原ERP。'
        output['foundation_01'].append(_fields(row, 'foundation_01', batch_id, source_label=label))
    if not output['foundation_01']:
        output['foundation_01'] = [_status_row('foundation_01', specs['foundation_01']['name'],
            '本批没有提供来源表覆盖清单，未宣称文件导出完整。', batch_id)]
    evidence=snapshot.get('account_control_evidence') or {}
    if 'control_08' in specs:
        output['control_08'] = []
    for document in evidence.get('documents',[]):
        # Preserve exact document identity/control facts without copying every
        # source transaction a second time into a single Feishu text cell.
        row={k:deepcopy(document.get(k)) for k in ('archive_id','filename','sha256','account','controls','measured','basis','issues','ok','evidence_hash')}
        row['name']=str(document.get('filename') or document.get('sha256'))
        row['category']='原始账单'
        label='原件已读取，按账户月份另行核对。' if document.get('ok') else '原件已读取，控制合计仍待补齐。'
        if document.get('basis') == 'transaction_statistics':
            row['category']='交易统计原件'
            label=('交易统计已对上' if document.get('ok') else '交易统计有差异')+'；账户资金另行核对。'
            detail=_statistics_description(document)
            if 'control_08' in specs:
                output['control_08'].append(_fields(row,'control_08',batch_id,
                    identity='statistics:'+str(document.get('archive_id') or document['sha256']),source_label=detail))
        output['foundation_01'].append(_fields(row,'foundation_01',batch_id,
            identity='document:'+str(document.get('archive_id') or document['sha256']),source_label=label))
    if 'control_08' in specs and not output['control_08']:
        output['control_08']=[_status_row('control_08', specs['control_08']['name'],
            '本批没有交易统计类原件，账户资金仍按资金流水核对。',batch_id,status='connected_empty')]
    for control in evidence.get('controls',[]):
        row={**deepcopy(control),'name':str(control['account'])+' / '+str(control['month']),
             'category':'账户月核对'}
        original=control.get('source_controls') or {};erp=control.get('erp_controls') or {}
        def money(value):
            return str(Decimal(value)/100) if type(value) is int else '待补'
        label=('核对通过' if control.get('ok') else '尚未核平')+'；原件/系统：'+str(original.get('row_count','待补'))+'/'+str(erp.get('row_count','待补'))+' 笔'
        label+='；收入 '+money(original.get('income_cents'))+'/'+money(erp.get('income_cents'))
        label+='；支出 '+money(original.get('expense_cents'))+'/'+money(erp.get('expense_cents'))
        label+='；期初 '+money(original.get('opening_cents'))+'，期末 '+money(original.get('closing_cents'))
        if control.get('full_month') is False:
            label+='；本月尚未结束'
        if not control.get('documents') and not erp.get('row_count') and not control.get('fragment_check'):
            label+='；本月无已导入流水，尚缺整月原件'
        if control.get('excluded_mirrors'):
            label+=f"；已排除重复导出 {len(control['excluded_mirrors'])} 笔"
        if control.get('statement_recovery_ids'):
            label+=f"；含原件补回 {len(control['statement_recovery_ids'])} 笔，仅核资金"
        if control.get('undated_account_hold'):
            label+="；本账户另有缺日期流水，集中待核"
        if partial := control.get('fragment_check'):
            label+=f"；原件逐笔吻合 {partial['matched_rows']}/{partial['original_rows']}，未据此确认月末余额"
        if control.get('missing_rows') or control.get('extra_rows'):
            label+='；系统缺 '+str(control.get('missing_rows',0))+' 笔，多 '+str(control.get('extra_rows',0))+' 笔'
        output['foundation_01'].append(_fields(row,'foundation_01',batch_id,
            identity='control:'+str(control['account'])+':'+str(control['month']),source_label=label))
    for account, sources in sorted(evidence.get('undated_by_account',{}).items()):
        raw={f"alipay_flows:{r.get('id')}":r for r in snapshot.get('tables',{}).get('alipay_flows',[])}
        for source in sources:
            original=raw.get(source,{})
            row={'id':source,'category':'缺交易日期','name':account+' / '+source,'source_id':source}
            output['foundation_01'].append(_fields(row,'foundation_01',batch_id,
                identity='undated:'+source,source_label='原流水金额 '+str(original.get('amount') or '待核')
                    +' 元，缺交易日期，未计入月流水。请核对原账单。'))
    for index,issue in enumerate(evidence.get('archive_issues',[])):
        row={**deepcopy(issue),'name':'原件 '+str(issue.get('file_id','')),'category':'原件待补'}
        output['foundation_01'].append(_fields(row,'foundation_01',batch_id,
            identity='archive-issue:'+str(index),source_label='原件未通过核对：'+str(issue.get('code',''))))
    metadata = {'id': 'batch', 'as_of': snapshot.get('as_of'), 'source_version': snapshot.get('source_version'),
                'formula_version': result.get('formula_version'), 'input_hash': result.get('input_hash'),
                'result_hash': result.get('result_hash'), 'can_publish': result.get('can_publish'),
                'note_revision': snapshot.get('note_revision', 0)}
    output['control_01'] = [_fields(metadata, 'control_01', batch_id, source_label='本批取数与公式版本；是否发布以发布回执为准。')]
    manifests = [{'id': key, 'record_count': len(rows), 'status': 'calculated'} for key, rows in sorted(result.get('datasets', {}).items())]
    manifests += [{'id': key, 'record_count': len(value.get('rows', [])), 'status': value.get('status')}
                  for key, value in sorted(snapshot.get('source_datasets', {}).items()) if isinstance(value, dict)]
    output['control_02'] = [_fields(row, 'control_02', batch_id, source_label='本批逐数据集行数；金额不相加。') for row in manifests] or [
        _status_row('control_02', specs['control_02']['name'], '本批未提供数据集清单。', batch_id)]
    checks = result.get('datasets', {}).get('checks', [])
    output['checks'] = [_fields(row, 'checks', batch_id, identity=row.get('id', index)) for index, row in enumerate(checks)] or [
        _status_row('checks', specs['checks']['name'], '本批没有独立复核回执，不代表所有检查通过。', batch_id, status='verification_not_supplied')]
    proof = deepcopy(publication) if publication else {'id': 'not-published', 'status': 'no_publication_receipt', 'batch_id': batch_id}
    output['control_04'] = [_fields(proof, 'control_04', batch_id, identity=proof.get('id', 'publication'),
        source_label='已提供本批发布回执，详情可查。' if publication else '本批尚无发布回执；当前展示为核对草稿。')]
    if 'control_06' in specs:
        # Lifecycle is finalized after financial freshness verification.
        output['control_06']=[]
    if 'control_07' in specs:
        output['control_07'] = [{**_fields(row,'control_07',batch_id),
            '计算方式':row['formula']} for row in result.get('datasets',{}).get('calculation_policies',[])] or [
                _status_row('control_07',specs['control_07']['name'],'此历史批次没有公式清单，不用新规则冒充旧公式。',batch_id)]
    expected = set(specs) - FORMULA_OWNED
    if set(output) != expected or set(output) & FORMULA_OWNED:
        raise ValueError('foundation_ownership_or_coverage_mismatch')
    return output


def _link(binding):
    app = str(binding.get('app_token') or binding.get('base_id') or '')
    table = str(binding.get('table_id') or binding.get('feishu_table_id') or '')
    if not re.fullmatch(r'[A-Za-z0-9]+', app) or not re.fullmatch(r'tbl[A-Za-z0-9]+', table):
        return None
    base=f'https://my.feishu.cn/base/{app}?table={table}'
    url=binding.get('feishu_url')
    # Only use the publisher's exact owned table/view, never an arbitrary URL.
    if isinstance(url,str) and url.startswith(base+'&view=') and re.fullmatch(r'vew[A-Za-z0-9]+',url.split('&view=',1)[1]):
        return url
    return base


def directory_rows(catalog, bindings, snapshot, result, batch_id, *, support_rows=None, formula_inputs=None):
    """One logical business entry; overflow links enumerate every physical part."""
    physical = physical_specs(catalog)
    specs = {s['table_key']: s for s in catalog['tables'] + catalog['support_tables']}
    supplied = {**(support_rows or {}), **(formula_inputs or {})}
    rows = []
    assigned = set()
    groups = {'finance_results': '财务结果', 'business_sources': '来源资料', 'tools_status': '工具状态', 'finance_calculation': '计算与依据'}
    for table in physical:
        key = table['key']; spec = specs.get(key, {})
        binding = bindings.get(key, {})
        url = _link(binding)
        if url:
            if url in assigned:
                raise ValueError('directory_duplicate_physical_table')
            assigned.add(url)
        dataset = spec.get('dataset', '') or ''
        source = snapshot.get('source_datasets', {}).get(dataset, {})
        count = None
        if key=='control_06':
            status='本批核对完成后自动更新处理进度'
        elif key in supplied:
            count = len(supplied[key]); status = '本批依据已整理'
        elif dataset.startswith('source__'):
            status = SOURCE_LABELS.get(source.get('status'), '来源状态未提供')
            if source.get('status') in ('connected', 'connected_empty'):
                count = len(source.get('rows', []))
        elif dataset in result.get('datasets', {}):
            count = len(projection.rows_for(spec, snapshot, result)); status = '本批并行试算'
        elif key.endswith('_directory'):
            status = '表格导航'
        else:
            status = '本批写入清单尚未提供'
        if not url:
            status = '物理表身份尚未核实；' + status
        part_count = binding.get('part_count', 1)
        if type(part_count) is not int or part_count < 1:
            raise ValueError('directory_invalid_partition_count:' + key)
        if part_count > 1:
            status += f'；共{part_count}张明细，请从全部明细入口查看。'
        row = {'内容/订单': table['name'], '分类': groups.get(table['base_key'], table['base_key']),
               '日期': str(snapshot.get('as_of', '')), '处理结果': status,
               '记录编号': f'{batch_id}:directory:{key}', '批次': str(batch_id), '来源编号': key,
               '详情': _json({'table_key': key, 'dataset': dataset, 'allowed_note': bool(spec.get('allowed_note') and not spec.get('read_only')),
                             'source_status': source.get('status'), 'base_key': table['base_key']})}
        if url:
            row['表格链接'] = {'text': '打开全部明细' if part_count > 1 or binding.get('partition_navigation') else '打开表格', 'link': url}
        if count is not None:
            row['记录数'] = count
        rows.append((table['base_key'], row))
    return {'finance_results_directory': [row for _, row in rows],
            'business_sources_directory': [row for base, row in rows if base == 'business_sources'],
            'tools_status_directory': [row for base, row in rows if base == 'tools_status']}
