"""Visible original purchase amounts, quantities, cent allocation and actual join."""
from app.services.unified_finance_feishu import field

TABLE = 'calculation_11'
OUTPUTS = ('基础分', '余数', '尾差份数', '尾差顺位', '实分摊分')
COMPONENT_LABELS = {'rock_slab':'岩板', 'drawer_rail':'抽屉轨道', 'led_strip':'灯带',
    'glass':'玻璃', 'electric_rail':'电力轨道', 'iron_pin':'铁销', 'connector':'连接片',
    'mini_handle':'mini把手', 'stainless_trim':'不锈钢装饰条', 'leg':'柜腿',
    'soft_pack':'软包', 'bed_board':'床铺板', 'back_panel':'背板',
    'aluminum_rail':'铝合金轨道', 'finished_goods':'外购成品',
    'rail_led':'轨道灯带配件', 'hardware':'五金配件'}
KNOWN_FLAGS = {TABLE: {name: '分摊输入已知' for name in OUTPUTS}}
KNOWN_FLAGS[TABLE].update({'整票金额':'分摊输入已知','本期分摊总额':'分摊输入已知','原票金额':'分摊输入已知','本单分摊':'分摊输入已知','替换预估':'预估替换已知'})


def install(calc):
    for spec in [field(n) for n in ('采购行编号','采购单号','分配数量','采购总数量','配件分项','处理结果')] + [field(n, 2, formatter='0') for n in
            ('原票全额分','账期月数','已过月数','截至月序','采购原额分', '分配数量单位', '采购数量单位', '稳定顺序', '分摊输入已知', '已核销', '替换原预估分','预估替换已知')]:
        calc.ensure_input_field(TABLE, spec)
    r = lambda n: calc.ref(TABLE, n)
    portion = calc.formula(TABLE, '账期金额分',
        f'ROUND({r("原票全额分")}*{r("截至月序")}/{r("账期月数")},0)-ROUND({r("原票全额分")}*{r("已过月数")}/{r("账期月数")},0)')
    base = calc.formula(TABLE, '基础分', f'IF({r("分摊输入已知")}=1,ROUNDDOWN({portion}*{r("分配数量单位")}/{r("采购数量单位")},0),0)')
    remainder = calc.formula(TABLE, '余数', f'IF({r("分摊输入已知")}=1,MOD({portion}*{r("分配数量单位")},{r("采购数量单位")}),0)')
    matches = [('批次', '批次'), ('采购行编号', '采购行编号')]
    floors = calc.filtered(TABLE, '基础分', TABLE, matches)
    tail = calc.formula(TABLE, '尾差份数', f'{portion}-{floors}')
    ahead = f'OR({calc.ref(TABLE,"余数",True)}>{remainder},AND({calc.ref(TABLE,"余数",True)}={remainder},{calc.ref(TABLE,"稳定顺序",True)}<{r("稳定顺序")}))'
    rank = calc.formula(TABLE, '尾差顺位', calc.filtered(TABLE, '记录编号', TABLE, matches, extra=[ahead], function='COUNTA'))
    calc.formula(TABLE, '实分摊分', f'IF({r("分摊输入已知")}=1,{base}+IF({rank}<{tail},1,0),0)')
    for label,operand in (('整票金额','原票全额分'),('本期分摊总额','账期金额分'),('原票金额','采购原额分'),('本单分摊','实分摊分'),('替换预估','替换原预估分')):
        calc.formula(TABLE,label,f'IF({r(KNOWN_FLAGS[TABLE][label])}=1,{r(operand)}/100,"待核金额")')
    for spec in (field('使用采购公式', 2, formatter='0'), field('采购分配依赖')):
        calc.ensure_input_field('foundation_13', spec)


def actual_expression(calc):
    return calc.filtered(TABLE, '实分摊分', 'foundation_13', [('批次','批次'), ('记录编号','采购分配依赖')])


def build_rows(calc, result):
    rows, expected = [], {}
    for item in result['datasets'].get('purchase_cost_allocations', []):
        known = 'allocated_cents' in item
        row = calc.base_row(item)
        applied = item['status'] == 'applied'
        paid = item.get('payment_allocated_cents')
        cleared = applied and known and (paid is None or paid == item['allocated_cents'])
        result_text = item.get('reason') or '待核'
        if applied:
            if cleared:
                result_text = '已替换对应预估并核销付款'
            elif paid:
                result_text = '已替换对应预估，部分付款'
            else:
                result_text = '已替换对应预估，未核销付款'
        row.update({'采购行编号': str(item['purchase_id']), '配件分项': COMPONENT_LABELS.get(item.get('subcomponent'), item.get('subcomponent') or ''),
            '采购单号': item.get('purchase_no') or '', '分配数量': item.get('quantity') or '',
            '采购总数量': item.get('purchase_quantity') or '',
            '处理结果': result_text,
            '原票全额分': item.get('bill_total_cents', item.get('amount_cents',0)),
            '账期月数':item.get('period_count',1),'已过月数':item.get('period_start',0),'截至月序':item.get('period_stop',1),
            '采购原额分': item.get('amount_cents',0), '分配数量单位': item.get('weight',0),
            '采购数量单位': item.get('denominator',1), '稳定顺序': item.get('sequence',0),
            '分摊输入已知': int(known), '已核销': int(cleared),
            '预估替换已知': int(type(item.get('replaced_estimate_cents')) is int),
            '替换原预估分': item.get('replaced_estimate_cents',0)})
        rows.append(row)
        group = [r for r in result['datasets']['purchase_cost_allocations'] if r['purchase_id']==item['purchase_id']]
        expected[row['记录编号']] = dict(zip(OUTPUTS, (
            item.get('floor_cents'), item.get('remainder'),
            item['amount_cents']-sum(r.get('floor_cents',0) for r in group) if known else None,
            sum(1 for r in group if (r.get('remainder',0)>item.get('remainder',0) or
                (r.get('remainder')==item.get('remainder') and r.get('sequence',0)<item.get('sequence',0)))) if known else None,
            item.get('allocated_cents'))))
        expected[row['记录编号']]['账期金额分'] = item.get('amount_cents',0)
        expected[row['记录编号']].update({'整票金额':item.get('bill_total_cents',item.get('amount_cents')),
            '本期分摊总额':item.get('amount_cents'),'原票金额':item.get('amount_cents'),
            '本单分摊':item.get('allocated_cents'),'替换预估':item.get('replaced_estimate_cents')})
    calc._unified_purchase_expected = {TABLE: expected}
    return {TABLE: rows}


def bind_actuals(calc, result, actuals):
    mapping = {calc.batch+':purchase-cost:'+r['link_key']: calc.batch+':'+r['id']
               for r in result['datasets'].get('purchase_cost_allocations', []) if r['status']=='applied'}
    seen = set()
    for row in actuals:
        dependency = mapping.get(row['记录编号'])
        row['使用采购公式'] = int(bool(dependency)); row['采购分配依赖'] = dependency or ''
        if dependency:
            if row.get('使用库存公式'):
                raise ValueError('purchase_and_inventory_actual_overlap')
            row['实际分'] = 0
            seen.add(row['记录编号'])
    if seen != set(mapping):
        raise ValueError('purchase_actual_formula_row_missing')


def expected_values(calc):
    return getattr(calc, '_unified_purchase_expected', {TABLE: {}})
