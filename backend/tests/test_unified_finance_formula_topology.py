"""Shard-specific IDs, formula versions, budgets and independent readback."""
from copy import deepcopy
import re

import pytest

from app.services.unified_finance_feishu import field,digest
from app.services.unified_finance_formula_topology import FormulaBudget, topology_generation
from app.services.unified_finance_formulas import FormulaCalculation
from app.services.unified_finance_schema import SPECIAL


class Client:
    def __init__(self, parts, specifications=None):
        self.state={'tables':{},'published_batches':[]}
        self._fields={};self._records={};self.calls=[];self.counter=0
        for logical,physical in parts.items():
            for key in physical:
                self.state['tables'][key]={'table_id':'tbl'+str(len(self.state['tables'])).zfill(14),'app_token':'same-base'}
                self._fields[key]={};self._records[key]=[]
                for spec in (specifications or SPECIAL).get(logical,[]):
                    self.add(key,spec)

    def add(self,key,spec):
        self.counter+=1
        value={**deepcopy(spec),'field_id':'fld'+str(self.counter).zfill(9)}
        self._fields[key][spec['field_name']]=value
        return deepcopy(value)

    def fields(self,key):
        return deepcopy(self._fields[key])

    def table_path(self,key):
        return key

    def records(self,key):
        return deepcopy(self._records[key])

    def request(self,method,path,*,json):
        self.calls.append((method,path,deepcopy(json)))
        key=path.split('/')[0]
        if method=='POST':
            assert json['field_name'] not in self._fields[key]
            return {'field':self.add(key,json)}
        assert method=='PUT'
        value=self._fields[key][json['field_name']]
        assert path.endswith('/'+value['field_id'])
        value.update(deepcopy(json))
        return {'field':deepcopy(value)}


def simple(parts=None,*,budget=None):
    parts=parts or {'source':['source','source__p02'],'dest':['dest','dest__p02']}
    specs={'source':[field('批次'),field('type'),field('amount',2)],'dest':[field('批次'),field('kind')]}
    client=Client(parts,specs)
    calc=FormulaCalculation(client,42,table_parts=parts,formula_generation=topology_generation(parts),formula_budget=budget)
    return client,calc


def full(parts):
    from app.services.unified_finance_formula_extensions import install_extension_inputs,install_extensions
    from app.services.unified_finance_inventory import install_inventory_formulas
    from app.services.unified_finance_inventory_bridge import install_inventory_bridge
    client=Client(parts)
    calc=FormulaCalculation(client,42,table_parts=parts,formula_generation=topology_generation(parts))
    install_extension_inputs(calc)
    install_inventory_formulas(calc)
    install_inventory_bridge(calc)
    calc.install()
    install_extensions(calc)
    return client,calc


def test_generation_is_stable_and_expansion_creates_new_generation():
    assert topology_generation({'foundation_04':['foundation_04']})!='g13c75c455a49'
    assert topology_generation({'b':['b'],'a':['a','a2']})==topology_generation({'a':['a','a2'],'b':['b']})
    assert topology_generation({'a':['a','a2']})!=topology_generation({'a':['a','a2','a3']})
    with pytest.raises(ValueError,match='generation_topology_mismatch'):
        FormulaCalculation(Client({'calculation_01':['calculation_01']}),1,
            table_parts={'calculation_01':['calculation_01']},formula_generation='g000000000000')


def test_filters_use_each_source_field_id_and_each_destination_field_id():
    client,calc=simple()
    expression=calc.filtered('source','amount','dest',[('批次','批次')],
        extra=[calc.ref('source','type',True)+'='+calc.ref('dest','kind')])
    calc.formula('dest','total',expression)
    for dest in ('dest','dest__p02'):
        value=calc.formulas[dest+':'+calc.topology.field_name('total')]
        assert value.startswith('SUM(SUM(') and '__UF_EXPR_' not in value
        for source in ('source','source__p02'):
            expected=(f'bitable::$table[{client.state["tables"][source]["table_id"]}].FILTER(AND('
                f'CurrentValue.$field[{client._fields[source]["批次"]["field_id"]}]='
                f'bitable::$table[{client.state["tables"][dest]["table_id"]}].$field[{client._fields[dest]["批次"]["field_id"]}],'
                f'CurrentValue.$field[{client._fields[source]["type"]["field_id"]}]='
                f'bitable::$table[{client.state["tables"][dest]["table_id"]}].$field[{client._fields[dest]["kind"]["field_id"]}]))'
                f'.$field[{client._fields[source]["amount"]["field_id"]}]')
            assert expected in value


def test_count_reduces_each_shard_count_then_adds_numbers():
    client,calc=simple()
    calc.formula('dest','count',calc.filtered('source','amount','dest',[('批次','批次')],function='COUNTA'))
    value=next(iter(calc.formulas.values()))
    assert value.startswith('SUM(COUNTA(') and value.count('COUNTA(')==2
    assert not value.startswith('COUNTA(SUM(')


def test_input_fields_are_created_on_missing_shard_even_if_first_has_it():
    client,calc=simple()
    client.add('source',field('new_input',2))
    assert 'new_input' not in calc.prepare_fields('source')
    calc.ensure_input_field('source',field('new_input',2))
    assert all('new_input' in client._fields[key] for key in ('source','source__p02'))
    assert len(client.calls)==1 and client.calls[0][1].startswith('source__p02/')


def test_full_original_builders_compile_with_split_self_joins_and_version_fields():
    counts={'calculation_01':3,'calculation_06':3,'calculation_07':2}
    parts={key:[key]+[key+'__p'+str(n).zfill(2) for n in range(2,counts.get(key,1)+1)] for key in SPECIAL}
    client,calc=full(parts)
    assert calc.formulas
    assert all('__UF_EXPR_' not in expression for expression in calc.formulas.values())
    from app.services.unified_finance_feishu import digest
    parity="g"+digest(["parity-v1",calc.topology.generation])[:12]
    balance="g"+digest(["statement-balance-v2-transfer-cell",calc.topology.generation])[:12]
    for name in calc.formulas:
        if name.split(":")[0] in ("calculation_16","calculation_17","calculation_19"):
            assert name.endswith(balance)
        elif name.startswith('foundation_25:') or name.split('__')[0] in {
                'calculation_10:待核销分','calculation_10:待核销','calculation_10:风险上限分','calculation_10:风险上限'}:
            assert name.endswith("g"+digest(["clearing-ledger-v2-wallet-refunds",calc.topology.generation])[:12])
        else:
            assert name.endswith((calc.topology.generation,parity))
    signed=calc.formulas["calculation_16:"+calc.actual_formula_name("calculation_16","有符号分")]
    assert "余额差" in signed and "还款" in signed and "划转收款" in signed and "ABS(" in signed
    for col in ("前笔余额分","本笔余额分","原流水分"):
        assert client._fields["calculation_16"][col]["field_id"] in signed
    assert calc.actual_formula_name("calculation_02","原收入分").endswith(parity)
    assert calc.actual_formula_name("calculation_02","成本分").endswith(calc.topology.generation)
    price=calc.formulas['calculation_07__p02:'+calc.topology.field_name('核算分')]
    for key in parts['calculation_07']:
        assert client.state['tables'][key]['table_id'] in price
        assert client._fields[key][calc.topology.field_name('基础核算分')]['field_id'] in price
    cash=calc.formulas['calculation_06__p03:'+calc.topology.field_name('待收合计分')]
    for key in parts['calculation_06']:
        assert client.state['tables'][key]['table_id'] in cash


def test_published_generation_is_preserved_when_next_generation_is_added():
    client,calc=simple()
    calc.formula('dest','out','1')
    old=deepcopy(client._fields)
    client.state['published_batches']=[41]
    parts={'source':['source','source__p02'],'dest':['dest','dest__p02','dest__p03']}
    client.state['tables']['dest__p03']={'table_id':'tbl00000000000099','app_token':'same-base'}
    client._fields['dest__p03']={};client._records['dest__p03']=[]
    for spec in (field('批次'),field('kind')):client.add('dest__p03',spec)
    newer=FormulaCalculation(client,42,table_parts=parts,formula_generation=topology_generation(parts))
    newer.formula('dest','out','2')
    for key in ('dest','dest__p02'):
        for name,value in old[key].items():assert client._fields[key][name]==value
    assert not any(method=='PUT' for method,path,value in client.calls)
    for physical in parts['dest']:
        client.state.setdefault('formula_upgrade_from',{})[physical+':'+newer.topology.field_name('out')]=digest('2')
    with pytest.raises(ValueError,match='formula_changed'):
        newer.formula('dest','out','3')


def test_readback_never_falls_back_to_matching_old_formula_values():
    client,calc=simple()
    calc.formula('dest','out','1')
    calc.expected_values=lambda result:{'dest':{'42:row':{'out':1}}}
    client._records['dest']=[{'record_id':'rec1','fields':{'记录编号':'42:row','批次':'42','out':1}}]
    assert calc.verify({},attempts=1)['state']=='failed'
    client._records['dest'][0]['fields'][calc.topology.field_name('out')]=1
    assert calc.verify({},attempts=1)['state']=='passed'
    client._records['dest__p02']=deepcopy(client._records['dest'])
    assert calc.verify({},attempts=1)['state']=='failed'


def test_unknown_flag_reads_only_active_generation():
    client,calc=simple()
    calc.formula('dest','out','0');calc.formula('dest','known','0')
    calc.expected_values=lambda result:{'dest':{'42:row':{'out':None}}}
    client._records['dest']=[{'record_id':'r','fields':{'记录编号':'42:row','批次':'42',
        'out':999,'known':1,calc.topology.field_name('out'):0,calc.topology.field_name('known'):0}}]
    assert calc.verify({},attempts=1,known_flags={'dest':{'out':'known'}})['state']=='passed'


@pytest.mark.parametrize('kind',['fields','chars','bytes','cross_base'])
def test_budget_or_cross_base_failure_happens_before_formula_write(kind):
    budget=(FormulaBudget(max_fields_per_table=2) if kind=='fields' else
            FormulaBudget(max_expression_chars=5) if kind=='chars' else
            FormulaBudget(max_expression_utf8_bytes=5) if kind=='bytes' else FormulaBudget())
    client,calc=simple(budget=budget)
    if kind=='cross_base':client.state['tables']['source__p02']['app_token']='other-base'
    expression=calc.filtered('source','amount','dest',[('批次','批次')])
    with pytest.raises(ValueError,match='budget_exceeded|cross_base_reference'):
        calc.formula('dest','out',expression)
    assert not client.calls


def test_uninstalled_old_formula_dependency_is_rejected():
    client,calc=simple()
    for key in ('dest','dest__p02'):client.add(key,field('old_formula',20,formula_expression='9'))
    with pytest.raises(ValueError,match='generation_dependency_not_installed'):
        calc.formula('dest','out',calc.ref('dest','old_formula'))
    assert not client.calls


def test_single_shard_compilation_matches_all_legacy_formulas_after_id_normalization():
    from app.services.unified_finance_formula_extensions import install_extension_inputs,install_extensions
    from app.services.unified_finance_inventory import install_inventory_formulas
    from app.services.unified_finance_inventory_bridge import install_inventory_bridge
    parts={key:[key] for key in SPECIAL}
    legacy_client=Client(parts)
    legacy=FormulaCalculation(legacy_client,42)
    install_extension_inputs(legacy);install_inventory_formulas(legacy);install_inventory_bridge(legacy)
    legacy.install();install_extensions(legacy)
    current_client,current=full(parts)
    def normalized(calc,client):
        tables={value['table_id']:key for key,value in client.state['tables'].items()}
        fields={value['field_id']:re.sub(r'__g[0-9a-f]{12}$','',name)
                for values in client._fields.values() for name,value in values.items()}
        return {re.sub(r'__g[0-9a-f]{12}$','',key):re.sub(r'\$field\[([^\]]+)\]',lambda m:'$field['+fields[m.group(1)]+']',
            re.sub(r'\$table\[([^\]]+)\]',lambda m:'$table['+tables[m.group(1)]+']',expression))
            for key,expression in calc.formulas.items()}
    assert normalized(legacy,legacy_client)==normalized(current,current_client)
    assert current.visible_formula_names('calculation_01')==set(current.formula_aliases('calculation_01').values())
    assert all(name.endswith(current.topology.generation) for name in current.visible_formula_names('calculation_01'))
    assert legacy.actual_formula_name('calculation_01','核算分')=='核算分'


def test_unknown_formula_create_is_read_back_before_another_create(monkeypatch):
    client,calc=simple()
    request=client.request
    fired=[]
    def unknown(method,path,*,json):
        response=request(method,path,json=json)
        if not fired:
            fired.append(True)
            raise TimeoutError('synthetic response lost after field creation')
        return response
    monkeypatch.setattr(client,'request',unknown)
    with pytest.raises(TimeoutError):calc.formula('dest','out','1')
    calc.formula('dest','out','1')
    creates=[call for call in client.calls if call[1].startswith('dest/')]
    assert len(creates)==1
    assert calc.actual_formula_name('dest','out') in client._fields['dest']
