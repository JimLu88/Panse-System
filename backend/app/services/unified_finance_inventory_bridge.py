"""Join original inventory formula claims into actual costs, once per coverage."""
from app.services.unified_finance_feishu import field,digest
from app.services.unified_finance_inventory import TABLE


def install_inventory_bridge(calc):
    key='foundation_13'
    for spec in (field('使用库存公式',2,formatter='0'),field('库存领用依赖')):
        calc.ensure_input_field(key,spec)
    condition=f'CONTAINTEXT({calc.ref(key,"库存领用依赖")},"|"&{calc.ref(TABLE,"原标识",True)}&"|")'
    amount=calc.filtered(TABLE,'核算成本分',key,[('批次','批次')],extra=[condition])
    previous=f'IF({calc.ref(key,"使用库存公式")}=1,{amount},{calc.ref(key,"实际分")})'
    from app.services.unified_finance_purchase_formulas import actual_expression
    calc.client.state.setdefault('formula_upgrade_from',{})['foundation_13:核算实际分']=digest(previous)
    calc.formula(key,'核算实际分',f'IF({calc.ref(key,"使用采购公式")}=1,{actual_expression(calc)},{previous})')
    # Known initial v1 -> current formula migration, bound to the precise old
    # expression. A human-edited formula still fails instead of being adopted.
    old=calc.filtered(key,'实际分','calculation_01',[('批次','批次'),('覆盖编号','记录编号')])
    calc.client.state.setdefault('formula_upgrade_from',{})['calculation_01:实际分']=digest(old)


def bind_inventory_actuals(calc,result,rows):
    # The inventory calculator's formula rows are the authoritative join IDs.
    formula_claims={r['id']:r for r in result.get('inventory',{}).get('formula_rows',[])}
    mappings={}
    for coverage in result.get('inventory_coverage',[]):
        if coverage.get('status')!='replaced_same_scope_estimate':continue
        actual_ids=coverage.get('actual_ids',[]);dependencies=coverage.get('claim_ids',[])
        if len(actual_ids)!=1 or not dependencies or len(set(dependencies))!=len(dependencies):
            raise ValueError('inventory_actual_formula_scope_invalid')
        if any(not isinstance(i,str) or '|' in i or i not in formula_claims for i in dependencies):
            raise ValueError('inventory_actual_formula_claim_missing')
        identity=f'{calc.batch}:{actual_ids[0]}'
        if identity in mappings:raise ValueError('inventory_actual_formula_reused')
        mappings[identity]=dependencies
    expected={};found=set()
    for row in rows:
        identity=row['记录编号'];amount=row['实际分']
        deps=mappings.get(identity,[])
        row['使用库存公式']=int(bool(deps));row['库存领用依赖']='|'+'|'.join(deps)+'|' if deps else ''
        if deps:
            found.add(identity)
            # The branch obtains actual stock cost from Feishu's original
            # allocation operands, not this Python expected result.
            row['实际分']=0
        expected[identity]={'核算实际分':amount}
    if found!=set(mappings):raise ValueError('inventory_actual_formula_row_missing')
    calc._unified_inventory_actual_expected={'foundation_13':expected}
    from app.services.unified_finance_purchase_formulas import bind_actuals
    bind_actuals(calc,result,rows)
    return rows


def expected_inventory_actuals(calc):
    return getattr(calc,'_unified_inventory_actual_expected',{'foundation_13':{}})
