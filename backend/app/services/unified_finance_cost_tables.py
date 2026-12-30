"""Separate cost tables, all reading the same immutable coverage formulas.

These are audit projections only. They never add components, allocate a payment,
infer an order from a name, or replace an estimate without the engine's evidence.
"""
import json
from copy import deepcopy

GROUPS = {
    'wood': ('货款木作', ('wood',)),
    'parts': ('配件材料', ('parts',)),
    'packing': ('打包', ('packing',)),
    'logistics': ('物流', ('logistics',)),
    'install': ('安装送装', ('install', 'installation')),
    'platform': ('平台费用', ('platform', 'platform_fee')),
    'tax': ('税费', ('tax', '税费')),
    'rent': ('房租', ('rent', '房租')),
    'salary': ('人工费用', ('salary', '人工费用')),
    'marketing': ('营销推广', ('marketing', '营销推广', 'historical_commission', '历史佣金')),
    'software': ('AI与软件', ('ai_software', 'AI与软件')),
    'samples': ('样品开发', ('sample_development', '样品开发')),
    'aftersales': ('售后', ('aftersales', '售后')),
    'pending': ('待核费用与其他', ()),
}
TABLES = tuple('coverage_' + key for key in GROUPS)
MONEY = {'原预估': 'estimate_cents', '实际费用': 'actual_cents',
         '已替换预估': 'replaced_estimate_cents', '最终扣费': 'cost_cents'}
KNOWN_FLAGS = {key: {name: name+'已知' for name in MONEY} for key in TABLES}
FIELD_SCALES = {key: {name: 100 for name in MONEY} for key in TABLES}
VISIBLE = {'月份', '订单编号', '费用项目', '覆盖范围', '覆盖依据'}


def current_columns(calc, key, fields):
    # Never include an old generation just because its label is unsuffixed.
    amount = calc.actual_formula_name(key, '最终扣费')
    if amount not in fields or fields[amount].get('type') != 20:
        raise ValueError('当前最终扣费公式缺失，保留上一视图')
    return (VISIBLE & set(fields)) | {amount}


def group_for(category):
    return next((key for key, (_, categories) in GROUPS.items() if category in categories), 'pending')


def attach(result, snapshot):
    normalized = snapshot.get('normalized')
    normalized = normalized if isinstance(normalized, dict) else {}
    components = normalized.get('components')
    components = components if isinstance(components, list) else []
    originals = {c['id']: c for c in components if isinstance(c, dict) and 'id' in c}
    tables = snapshot.get('tables')
    tables = tables if isinstance(tables, dict) else {}
    flow_rows = tables.get('alipay_flows')
    flow_rows = flow_rows if isinstance(flow_rows, list) else []
    flows = {f'alipay_flows:{f["id"]}': f for f in flow_rows if isinstance(f, dict) and 'id' in f}
    rows = []
    seen = set()
    for span in result.get('formula_rows', []):
        if span['id'] in seen:
            raise ValueError('cost_coverage_identity_duplicate')
        seen.add(span['id'])
        source = originals.get(span['component_id'], {})
        evidence = {a['id']: a.get('evidence') for a in source.get('actuals', [])}
        estimate, actual, cost = (span.get(k) for k in ('estimate_cents', 'actual_cents', 'cost_cents'))
        replaced = estimate + actual - cost if all(type(v) is int for v in (estimate, actual, cost)) else None
        has_actual = bool(span.get('actual_ids'))
        status = ('金额待核' if cost is None else '实账已覆盖本段预估' if span['final'] and has_actual
                  else '实账未结清，保留未覆盖预估' if has_actual else '保留预估，未有实账覆盖')
        group = group_for(span['category'])
        basis = source.get('source_basis', {})
        flow = flows.get(basis.get('source_id'), {})
        payment = str(basis.get('payment_cash_id') or '')
        if not flow and payment.startswith('alipay:'):
            flow = flows.get('alipay_flows:'+payment.split(':',1)[1], {})
        if basis.get('management_reserve') and span['category']!='待核杂费' and not has_actual:
            status = '用途已归类，凭证待核，原预留只保留一次'
        elif basis.get('management_reserve') and not has_actual:
            status = '待核支出预留；尚未核实是否已含在订单费用'
        rows.append({'id': span['id'], 'component_id': span['component_id'],
            'order_id': span.get('order_id'), 'month': span['month'], 'category': span['category'],
            'group': group, 'name': GROUPS[group][0], 'estimate_cents': estimate,
            'actual_cents': actual, 'replaced_estimate_cents': replaced, 'cost_cents': cost,
            'coverage_start': span['start'], 'coverage_quantity': span['quantity'],
            'component_quantity': span['estimate_quantity'], 'final': span['final'],
            'actual_ids': list(span.get('actual_ids', [])),
            'evidence': {key: deepcopy(evidence.get(key)) for key in span.get('actual_ids', [])},
            'source_basis': deepcopy(basis), 'treatment': status,
            'payment_reference': {k:flow.get(k) for k in ('id','transaction_no','transaction_time','remark')} if flow else {},
            'description': str(flow.get('remark') or '')})
    result['datasets']['cost_coverage'] = rows


def install_inputs(calc):
    for key in TABLES:
        calc.prepare_fields(key)


def install_formulas(calc):
    for key in TABLES:
        matches = [('批次', '批次'), ('记录编号', '计算行编号')]
        refs = {label: calc.filtered('calculation_01', column, key, matches)
                for label, column in (('原预估', '预估分'), ('实际费用', '实际分'), ('最终扣费', '核算分'))}
        refs['已替换预估'] = f'({refs["原预估"]}+{refs["实际费用"]}-{refs["最终扣费"]})'
        for label, expression in refs.items():
            calc.formula(key, label, f'IF({calc.ref(key,label+"已知")}=1,({expression})/100,"待核金额")')


def build_rows(calc, result):
    rows = {key: [] for key in TABLES}
    for item in result['datasets'].get('cost_coverage', []):
        row = calc.base_row(item)
        if item.get('description'):
            row['内容/订单'] = item['description'][:120]
        row.update({'计算行编号': row['记录编号'], '费用项目': item['name'] if item['group']!='pending' else item['category'],
            '覆盖范围': '整项' if item['coverage_start']==0 and item['coverage_quantity']==item['component_quantity'] else f'起点{item["coverage_start"]}，数量{item["coverage_quantity"]}/{item["component_quantity"]}',
            '覆盖依据': item['treatment'],
            '详情': json.dumps(item, ensure_ascii=False, sort_keys=True),
            **{name+'已知': int(type(item[source]) is int) for name, source in MONEY.items()}})
        if item['category']=='待核杂费' and item.get('payment_reference',{}).get('id'):
            ref = item['payment_reference']
            row['内容/订单'] = f"{str(ref.get('transaction_time') or '')[:10]} · 流水{ref['id']} · {item.get('description') or '待核'}"
        if item.get('source_basis', {}).get('rule') == 'erp_custom_fallback_85_20260617_missing_cost_v1':
            row['费用项目'] = '定制整单预估'
            row['覆盖依据'] = item['source_basis']['formula_description'] + '；' + item['treatment']
        if item.get('source_basis', {}).get('rule') == 'saved_historical_expense_detail_v1':
            row['费用项目'] = item['source_basis']['expense_label']
            row['订单编号'] = item['source_basis']['historical_order_id']
            row['覆盖依据'] = '原费用分项；总额与本金不再相加；' + item['treatment']
            if item['source_basis'].get('sales_order_linked') is False:
                row['覆盖依据'] = '原费用记录直接归月，未关联销售订单；' + item['treatment']
        if item.get('source_basis', {}).get('rule') == 'explicit_platform_extra_original_v1':
            row['费用项目'] = item['source_basis']['expense_label']
            row['覆盖依据'] = '原件额外服务费；原平台费和消费券预估保留；' + item['treatment']
            if item['source_basis'].get('sales_order_included') is False:
                row['订单编号'] = item['source_basis']['original_order_id']
                row['覆盖依据'] = '原订单未计销售，真实服务费仍单独核算；' + item['treatment']
            if item['source_basis'].get('expense_month_provisional'):
                row['覆盖依据'] = '原订单缺失，按已扣款保留费用，暂列付款月；核准后调整原月份，不重复扣费'
        credit = item.get('source_basis', {}).get('card_refund')
        if credit:
            row['费用项目'] = '流量金卡'
            row['覆盖依据'] = (f"付款 #{credit['payment_id']} 减 {credit['returned_on']} "
                              f"同单退回 #{credit['refund_id']}，冲回原支出，不再冲充值")
        rows['coverage_'+item['group']].append(row)
    return rows


def expected_values(calc, result):
    expected = {key: {} for key in TABLES}
    for item in result['datasets'].get('cost_coverage', []):
        expected['coverage_'+item['group']][f'{calc.batch}:{item["id"]}'] = {
            name: item[source] for name, source in MONEY.items()}
    return expected
