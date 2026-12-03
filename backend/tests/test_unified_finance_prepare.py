"""Preparation may reuse metadata; execution must still detect later edits."""
from collections import Counter
from copy import deepcopy
from types import SimpleNamespace

import pytest

from app.services.unified_finance_adapter import UnifiedFinanceFeishuAdapter
from app.services.unified_finance_catalog import get_catalog
from app.services.unified_finance_engine import calculate
from app.services.unified_finance_feishu import BASE_ALIASES, BASE_NAMES, ShadowFeishu
from app.services.unified_finance_formulas import FormulaCalculation
from app.services.unified_finance_schema import physical_specs
from tests.test_unified_finance_engine import component, order, snapshot


class SchemaRemote(ShadowFeishu):
    def __init__(self):
        self.reads=Counter();self.creates=Counter();self.remote_fields={};self.rows={}
        state={'bases':{key:{'app_token':key} for key in BASE_NAMES},'tables':{}}
        for spec in physical_specs(get_catalog()):
            key=spec['key'];base=BASE_ALIASES.get(spec['base_key'],spec['base_key'])
            state['tables'][key]={'app_token':base,'table_id':key,'name':spec['name'],'base_key':base}
            fields=[{'field_name':'名称','type':1,'is_primary':True},*spec['fields']]
            self.remote_fields[key]={f['field_name']:{**deepcopy(f),'field_id':f'{key}_{i}'} for i,f in enumerate(fields)}
        super().__init__(None,state,lambda state:None)

    def fields(self,key):
        self.reads[key]+=1
        return deepcopy(self.remote_fields[key])

    def request(self,method,path,**kwargs):
        if path.endswith('/tables'):
            app=path.split('/')[-2]
            return {'items':[t for t in self.state['tables'].values() if t['app_token']==app],'has_more':False}
        key=next(k for k in self.state['tables'] if path.startswith(self.table_path(k)+'/'))
        spec=deepcopy(kwargs['json'])
        if method=='POST':
            self.creates[key,spec['field_name']]+=1
            spec['field_id']=f'{key}_{len(self.remote_fields[key])}'
        elif method=='PUT':
            name=next(n for n,f in self.remote_fields[key].items() if f['field_id']==path.split('/')[-1])
            spec={**self.remote_fields[key].pop(name),**spec}
        else:
            raise AssertionError((method,path))
        self.remote_fields[key][spec['field_name']]=spec
        return {'field':deepcopy(spec)}

    def append_records(self,key,rows):
        self.rows[key]=[{'record_id':str(i),'fields':deepcopy(row)} for i,row in enumerate(rows)]

    def records(self,key):
        return deepcopy(self.rows.get(key,[]))

    def fixed_view(self,key,*args,**kwargs):
        return f'https://local.invalid/{key}'


def planned():
    client=SchemaRemote();adapter=UnifiedFinanceFeishuAdapter(None)
    source=snapshot(orders=[order()],components=[component()]);result=calculate(source)
    batch=SimpleNamespace(id=1,source_manifest={'fingerprint':'source'},result_hash='result')
    plan=adapter._plan(client,source,result,batch)
    adapter._plans[batch.id]=plan
    return client,adapter,source,result,batch,plan


def test_long_source_details_are_fully_sealed_and_late_segment_edit_is_rejected():
    import json
    client=SchemaRemote();adapter=UnifiedFinanceFeishuAdapter(None)
    source=snapshot(orders=[order()],components=[component()])
    original={'id':'price-long','detail':'真实材料😀'*10000}
    source['normalized']['price_snapshots']=[original]
    result=calculate(source)
    batch=SimpleNamespace(id=1,source_manifest={'fingerprint':'source'},result_hash='result')
    plan=adapter._plan(client,source,result,batch);adapter._plans[batch.id]=plan
    row=plan['sealed']['foundation_17'][0]
    names=sorted(n for n in row if n.startswith('详情续'))
    assert names and all(client.remote_fields['foundation_17'][n]['type']==1 for n in names)
    assert json.loads(row['详情']+''.join(row[n] for n in names))==original
    assert source['normalized']['price_snapshots']==[original]
    plan['calc'].verify=lambda *args,**kwargs:{'state':'passed','checked_fields':1,'difference_count':0}
    append=client.append_records
    def write(key,rows):
        append(key,rows)
        if key==list(plan['sealed'])[-1]:
            client.rows['foundation_17'][0]['fields'][names[-1]]='changed tail'
    client.append_records=write
    with pytest.raises(ValueError,match='external_value_readback_mismatch'):
        adapter.execute(snapshot=source,result=result,batch=batch,state={},checkpoint=lambda _:None)


def test_each_preparation_reads_every_table_once_and_next_preparation_reads_again():
    client,adapter,source,result,batch,first=planned()
    assert set(client.reads)=={s['key'] for s in physical_specs(get_catalog())}
    assert set(client.reads.values())=={1}
    for identity,expression in first['calc'].formulas.items():
        key,name=identity.split(':',1)
        assert first['calc'].fields[key][name]['property']['formula_expression']==expression
    second=adapter._plan(client,source,result,batch)
    assert set(client.reads.values())=={2}
    assert first['contract']==second['contract']


def test_next_prepare_rejects_a_changed_remote_field_instead_of_reusing_old_metadata():
    client,adapter,source,result,batch,plan=planned()
    client.remote_fields['calculation_01']['预估分']['type']=1
    with pytest.raises(ValueError,match='formula_changed'):
        adapter._plan(client,source,result,batch)


def test_unknown_field_create_is_read_back_before_retry_not_created_twice():
    client=SchemaRemote();calc=FormulaCalculation(client,1)
    original=client.request
    def uncertain(*args,**kwargs):
        original(*args,**kwargs)
        raise TimeoutError('response lost after creation')
    client.request=uncertain
    spec={'field_name':'new evidence input','type':1}
    with pytest.raises(TimeoutError):
        calc.ensure_input_field('calculation_01',spec)
    client.request=original
    calc.ensure_input_field('calculation_01',spec)
    assert client.creates['calculation_01',spec['field_name']]==1
    assert client.reads['calculation_01']==2


@pytest.mark.parametrize('stage,error',[
    ('initial_formula','formula_changed_during_calculation'),
    ('final_formula','formula_changed_during_projection'),
    ('final_input','external_value_readback_mismatch'),
    ('final_result','external_value_readback_mismatch'),
])
def test_prepare_cache_cannot_hide_execution_or_final_projection_edits(stage,error):
    client,adapter,source,result,batch,plan=planned()
    verifies=0
    def verify(*args,**kwargs):
        nonlocal verifies
        verifies+=1
        if (stage=='initial_formula' and verifies==1) or (stage=='final_formula' and verifies==2):
            identity=next(iter(plan['calc'].formulas));key,name=identity.split(':',1)
            client.remote_fields[key][name]['property']['formula_expression']='0'
        return {'state':'passed','checked_fields':1,'difference_count':0}
    plan['calc'].verify=verify
    reads=Counter();original=adapter._readback
    wanted=plan['inputs'] if stage=='final_input' else plan['sealed']
    target=next(key for key,rows in wanted.items() if rows)
    def readback(client,key,rows,batch_id):
        reads[key]+=1
        if stage in ('final_input','final_result') and key==target and reads[key]==(2 if stage=='final_input' else 1):
            row=client.rows[key][0]['fields']
            name=next(n for n in row if n not in ('记录编号','批次','你的备注') and isinstance(row[n],str))
            row[name]='concurrent edit'
        return original(client,key,rows,batch_id)
    adapter._readback=readback
    with pytest.raises(ValueError,match=error):
        adapter.execute(snapshot=source,result=result,batch=batch,state={},checkpoint=lambda state:None)
    assert any(count>1 for count in client.reads.values())


@pytest.mark.parametrize('edit,error',[
    ('text','external_value_readback_mismatch'),
    ('extra_row','external_row_set_mismatch'),
    ('amount','external_amount_readback_mismatch'),
])
def test_final_barrier_detects_early_result_edits_after_last_projection_write(edit,error):
    client,adapter,source,result,batch,plan=planned()
    plan['calc'].verify=lambda *args,**kwargs:{'state':'passed','checked_fields':1,'difference_count':0}
    target='reports_monthly' if edit=='amount' else next(k for k,v in plan['sealed'].items() if v)
    final_key=list(plan['sealed'])[-1]
    assert target!=final_key
    append=client.append_records
    def write(key,rows):
        append(key,rows)
        if key!=final_key:return
        record=client.rows[target][0];fields=record['fields']
        if edit=='extra_row':
            extra=deepcopy(record);extra['record_id']='foreign'
            extra['fields']['记录编号']=str(batch.id)+':unexpected'
            client.rows[target].append(extra)
        elif edit=='amount':
            field=next(k for k,v in fields.items() if type(v) in (int,float))
            fields[field]+=1
        else:
            field=next(k for k,v in fields.items() if isinstance(v,str) and k not in ('记录编号','批次','你的备注'))
            fields[field]='edited after later tables'
    client.append_records=write
    with pytest.raises(ValueError,match=error):
        adapter.execute(snapshot=source,result=result,batch=batch,state={},checkpoint=lambda state:None)
    assert 'verified_navigation_candidate' not in client.state


def test_all_sealed_rows_are_read_once_only_after_all_projections_exist():
    client,adapter,source,result,batch,plan=planned()
    plan['calc'].verify=lambda *args,**kwargs:{'state':'passed','checked_fields':1,'difference_count':0}
    reads=Counter();readback=adapter._readback
    def read(reader,key,rows,batch_id):
        reads[key]+=1
        if key in plan['sealed']:assert set(plan['sealed'])<=set(client.rows)
        return readback(reader,key,rows,batch_id)
    adapter._readback=read
    proof=adapter.execute(snapshot=source,result=result,batch=batch,state={},checkpoint=lambda state:None)
    assert proof['state']=='passed'
    assert all(reads[k]==1 for k in plan['sealed'])
    assert all(reads[k]==2 for k in plan['inputs'])
