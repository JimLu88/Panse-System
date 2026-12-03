import pytest
from app.services.unified_finance_feishu import ShadowFeishu, number


def test_url_response_metadata_preserves_exact_link_label_and_unknown_properties():
    from app.services.unified_finance_feishu import scalar
    from app.services.unified_finance_rolling import matches, signature
    expected={'link':'https://my.feishu.cn/base/example?table=one','text':'打开表格'}
    observed={**expected,'type':'url'}
    assert scalar(observed)==expected
    assert observed['type']=='url'
    assert matches({'链接':observed},{'链接':expected})
    assert signature({'链接':observed},['链接'],[])==signature({'链接':expected},['链接'],[])
    for changed in ({**observed,'link':expected['link']+'2'},
                    {**observed,'text':'不同标题'}, {**observed,'type':'other'},
                    {**observed,'extra':'unknown'}, {'link':expected['link'],'type':'url'}):
        assert not matches({'链接':changed},{'链接':expected})


def test_observed_feishu_15_digit_limit_blocks_before_requests():
    from app.services.unified_finance_feishu import validate_numeric_rows
    validate_numeric_rows([{'金额':999999999999999},{'金额':-999999999999999}])
    for amount in (9007199254740989,1000000000000000,1.234567890123456,float('nan')):
        c=client();c.records=lambda key:pytest.fail('precision rejected before API')
        with pytest.raises(ValueError,match='precision_limit'):
            c.append_records('t',[{'记录编号':'bad','金额':amount}])


def client():
    c=ShadowFeishu(None,{'tables':{'t':{'table_id':'tbl1','app_token':'new_app'}},'bases':{},'operations':{}},lambda s:None)
    return c


def test_integer_formula_result_rejects_bool_fraction_and_missing():
    for value in (True,None,'NaN','1.1',2**53):
        with pytest.raises((ValueError,TypeError)):
            number(value)
    assert number('101')==101


def test_lightweight_notes_read_keeps_cleared_notes_and_checks_every_page():
    import json
    c=client();calls=[]
    pages=[{'items':[{'record_id':'a','fields':{'你的备注':'AI软件'}}],'has_more':True,'page_token':'next'},
           {'items':[{'record_id':'b','fields':{}}],'has_more':False}]
    def request(method,path,**kwargs):
        calls.append(kwargs['params']);return pages.pop(0)
    c.request=request
    rows=c.notes_records('t')
    assert len(rows)==2 and rows[1]['fields']=={}
    assert json.loads(calls[0]['field_names'])==['记录编号','批次','你的备注']
    assert calls[1]['page_token']=='next'
    c.request=lambda *a,**kw:{'items':[],'has_more':True,'page_token':'same'}
    with pytest.raises(ValueError,match='notes_pagination_token_invalid'):
        c.notes_records('t')


def test_unknown_partial_batch_is_not_rechunked_and_replayed():
    c=client(); c.state['operations']['old']={'state':'unknown','table':'t','identities':['a','b']}
    c.records=lambda key:[{'record_id':'recA','fields':{'记录编号':'a','金额':100}}]
    calls=[];c.request=lambda *args,**kw:calls.append((args,kw))
    with pytest.raises(ValueError,match='unknown_not_replayed:b'):
        c.append_records('t',[{'记录编号':'a','金额':100},{'记录编号':'b','金额':200}])
    assert not calls


def test_unknown_but_fully_read_back_is_collected_without_write():
    c=client();c.state['operations']['old']={'state':'unknown','table':'t','identities':['a']}
    c.records=lambda key:[{'record_id':'recA','fields':{'记录编号':'a','金额':'100','你的备注':'人工留存'}}]
    c.request=lambda *a,**kw:pytest.fail('must not write')
    assert c.append_records('t',[{'记录编号':'a','金额':100,'你的备注':''}])=={'a':'recA'}


def test_changed_remote_financial_value_cannot_be_overwritten():
    c=client();c.records=lambda key:[{'record_id':'a','fields':{'记录编号':'a','金额':'101'}}]
    with pytest.raises(ValueError,match='immutable_remote_row_changed'):
        c.append_records('t',[{'记录编号':'a','金额':100}])


def test_fixed_view_rejects_or_filter_with_extra_version():
    c=client();c.fields=lambda key:{'批次':{'field_id':'batch'},'记录编号':{'field_id':'id','is_primary':True}}
    c.page_all=lambda path:[{'view_name':'版本 1','view_id':'v'}]
    c.request=lambda method,path,**kw:({'view':{'property':{'filter_info':{'conjunction':'or','conditions':[
        {'field_id':'batch','operator':'is','value':'["1"]'}, {'field_id':'batch','operator':'is','value':'["2"]'}]}}}} if method=='GET' else {})
    with pytest.raises(ValueError,match='version_filter_readback_failed'):
        c.fixed_view('t',1)


def table_remote(*, registered=True, name='库存资产计算'):
    from copy import deepcopy
    state={'bases':{'calculation':{'app_token':'new_app'}},'tables':{},'operations':{}}
    if registered:
        state['tables']['calculation_07']={'app_token':'new_app','table_id':'tbl7',
            'name':name,'base_key':'calculation'}
    c=ShadowFeishu(None,state,lambda s:None)
    remote=[{'table_id':'tbl7','name':name,'unrelated_data':{'human_note':'手填保留','records':23}}]
    calls=[];checkpoints=[]
    c.checkpoint=lambda s:checkpoints.append(deepcopy(s))
    c.page_all=lambda path:deepcopy(remote)
    def request(method,path,**kwargs):
        calls.append((method,path,deepcopy(kwargs)))
        assert method=='PATCH' and path.endswith('/tables/tbl7')
        remote[0]['name']=kwargs['json']['name']
        return {}
    c.request=request
    spec={'key':'calculation_07','name':'产品历史版本计价','previous_names':['库存资产计算'],'fields':[]}
    return c,remote,calls,checkpoints,spec


@pytest.mark.parametrize('registered',[True,False])
def test_exact_catalog_old_name_renames_same_table_and_retains_all_content(registered):
    c,remote,calls,checkpoints,spec=table_remote(registered=registered)
    result=c.ensure_tables('calculation',[spec])
    assert result['calculation_07']['table_id']=='tbl7'
    assert len(calls)==1 and calls[0][2]['json']=={'name':'产品历史版本计价'}
    assert remote[0]['unrelated_data']=={'human_note':'手填保留','records':23}
    claimed=next(s['tables']['calculation_07'] for s in checkpoints
                 if s['tables'].get('calculation_07',{}).get('rename'))
    assert claimed['rename']=={'from':'库存资产计算','to':'产品历史版本计价','status':'unknown'}
    assert 'rename' not in result['calculation_07']
    c.ensure_tables('calculation',[spec])
    assert len(calls)==1


@pytest.mark.parametrize('mode',['both_names','duplicate_old','two_old_aliases'])
def test_ambiguous_name_transition_is_blocked_before_any_write(mode):
    c,remote,calls,_,spec=table_remote()
    other={'table_id':'tbl_other','name':spec['name'] if mode=='both_names' else '库存资产计算'}
    if mode=='two_old_aliases':
        other['name']='更早的计价表';spec['previous_names'].append(other['name'])
    remote.append(other)
    with pytest.raises(ValueError,match='table_name_transition_ambiguous|duplicate_remote_table_name'):
        c.ensure_tables('calculation',[spec])
    assert not calls and c.state['tables']['calculation_07']['name']=='库存资产计算'


@pytest.mark.parametrize('change,error',[
    ({'table_id':'wrong'},'table_identity_changed'),
    ({'app_token':'other_app'},'table_base_identity_changed'),
    ({'base_key':'finance'},'table_base_identity_changed'),
    ({'table_id':None,'status':'claimed'},'owned_table_missing_or_create_unknown'),
])
def test_known_binding_cannot_be_replaced_during_rename(change,error):
    c,_,calls,_,spec=table_remote()
    c.state['tables']['calculation_07'].update(change)
    with pytest.raises(ValueError,match=error):
        c.ensure_tables('calculation',[spec])
    assert not calls


def test_timeout_after_rename_is_resolved_by_one_real_read_without_another_put():
    c,remote,calls,_,spec=table_remote()
    send=c.request;reads=[];read=c.page_all
    c.page_all=lambda path:(reads.append(path),read(path))[1]
    def request(*args,**kwargs):
        send(*args,**kwargs)
        raise TimeoutError('response lost after rename')
    c.request=request
    result=c.ensure_tables('calculation',[spec])
    assert result['calculation_07']['table_id']=='tbl7' and len(reads)==2 and len(calls)==1
    assert 'rename' not in result['calculation_07'] and remote[0]['name']==spec['name']


def test_pending_rename_does_not_retry_then_collects_delayed_completion():
    c,remote,calls,_,spec=table_remote()
    def request(*args,**kwargs):
        calls.append((args,kwargs));raise TimeoutError('outcome unknown')
    c.request=request
    for _ in range(2):
        with pytest.raises(ValueError,match='table_rename_unknown_readback_required'):
            c.ensure_tables('calculation',[spec])
    assert len(calls)==1 and c.state['tables']['calculation_07']['rename']['status']=='unknown'
    remote[0]['name']=spec['name']
    result=c.ensure_tables('calculation',[spec])
    assert len(calls)==1 and 'rename' not in result['calculation_07']


def test_pending_rename_cannot_switch_target_or_adopt_another_table():
    c,remote,calls,_,spec=table_remote()
    c.state['tables']['calculation_07']['rename']={'from':'库存资产计算','to':spec['name'],'status':'unknown'}
    changed={**spec,'name':'临时改名'}
    with pytest.raises(ValueError,match='table_rename_contract_changed'):
        c.ensure_tables('calculation',[changed])
    remote[0].update(name=spec['name'],table_id='replacement_table')
    with pytest.raises(ValueError,match='table_identity_changed'):
        c.ensure_tables('calculation',[spec])
    assert not calls


def test_unregistered_similar_name_is_never_used_as_rename_permission():
    c,remote,calls,_,spec=table_remote(name='库存资产计算临时副本')
    with pytest.raises(ValueError,match='owned_table_missing_or_create_unknown'):
        c.ensure_tables('calculation',[spec])
    assert not calls and remote[0]['name']=='库存资产计算临时副本'


def test_other_key_binding_and_cross_spec_alias_collision_are_blocked():
    c,_,calls,_,spec=table_remote(registered=False)
    c.state['tables']['other']={'app_token':'new_app','table_id':'tbl7'}
    with pytest.raises(ValueError,match='table_identity_owned_by_other_key'):
        c.ensure_tables('calculation',[spec])
    c.state['tables'].clear()
    with pytest.raises(ValueError,match='table_identity_selected_twice'):
        c.ensure_tables('calculation',[spec,{**spec,'key':'other','name':'另一个名称'}])
    assert not calls


def test_successful_rename_response_cannot_replace_persisted_readback():
    c,_,calls,_,spec=table_remote()
    c.request=lambda *args,**kwargs:(calls.append((args,kwargs)),{'table_id':'tbl7','name':spec['name']})[1]
    with pytest.raises(ValueError,match='table_rename_unknown_readback_required'):
        c.ensure_tables('calculation',[spec])
    assert len(calls)==1 and c.state['tables']['calculation_07']['rename']['status']=='unknown'


@pytest.mark.parametrize('key,old,new',[
    ('calculation_07','库存资产计算','产品历史版本计价'),
    ('calculation_08','异常与未覆盖预留计算','预付预算与未覆盖预留计算'),
])
def test_current_catalog_rename_contract_reuses_real_previous_name(key,old,new):
    from app.services.unified_finance_catalog import get_catalog
    from app.services.unified_finance_schema import physical_specs
    spec=next(s for s in physical_specs(get_catalog()) if s['key']==key)
    assert spec['name']==new and spec['previous_names']==[old]
    c,remote,calls,_,_=table_remote(registered=False,name=old)
    c.state['tables'][key]={'app_token':'new_app','table_id':'tbl7','name':old,'base_key':'calculation'}
    assert c.ensure_tables('calculation',[spec])[key]['table_id']=='tbl7'
    assert len(calls)==1 and remote[0]['name']==new


def http_remote(monkeypatch, handler):
    import httpx
    import app.services.unified_finance_feishu as module
    original=httpx.Client;created=[]
    def factory(**kwargs):
        value=original(transport=httpx.MockTransport(handler),**kwargs)
        created.append(value);return value
    monkeypatch.setattr(module.httpx,'Client',factory)
    monkeypatch.setattr(module.fc,'_headers',lambda db:{'Authorization':'Bearer test-only','Content-Type':'application/json'})
    monkeypatch.setattr(module.fc,'_req',lambda *a,**kw:pytest.fail('must not use shared transport'))
    return client(),created


def test_dedicated_http_client_reuses_connections_timeout_and_closes(monkeypatch):
    import httpx
    from app.services import feishu_client as shared
    requests=[]
    def handler(request):
        requests.append(request)
        return httpx.Response(200,json={'code':0,'data':{'ok':True}})
    c,created=http_remote(monkeypatch,handler)
    assert not created
    assert c.request('GET','/bitable/v1/apps')=={'ok':True}
    assert c.request('PATCH','/bitable/v1/apps/a/tables/t',json={'name':'新名称'})=={'ok':True}
    assert len(created)==1 and len(requests)==2 and shared._TIMEOUT==15
    assert requests[0].extensions['timeout']=={'connect':10.0,'read':45.0,'write':45.0,'pool':10.0}
    assert requests[0].headers['Authorization']=='Bearer test-only'
    c.close();c.close()
    assert created[0].is_closed
    with pytest.raises(RuntimeError,match='client_closed'):c.request('GET','/bitable/v1/apps')


@pytest.mark.parametrize('method',['POST','PUT','PATCH','DELETE'])
def test_write_transport_timeout_is_one_attempt_and_preserves_unknown_cause(monkeypatch,method):
    import httpx
    from app.services import feishu_client as shared
    calls=[]
    def handler(request):
        calls.append(request)
        raise httpx.ReadTimeout('write response unknown',request=request)
    c,created=http_remote(monkeypatch,handler)
    with pytest.raises(shared.FeishuError) as caught:
        c.request(method,'/bitable/v1/apps/a/tables/t',json={'name':'value'})
    assert len(calls)==1 and isinstance(caught.value.__cause__,httpx.ReadTimeout)
    assert caught.value.code is None
    c.close()


@pytest.mark.parametrize('succeed',[True,False])
def test_get_network_retry_is_bounded_to_one_reread(monkeypatch,succeed):
    import httpx
    from app.services import feishu_client as shared
    calls=[]
    def handler(request):
        calls.append(request)
        if len(calls)==1 or not succeed:raise httpx.ReadTimeout('read unavailable',request=request)
        return httpx.Response(200,json={'code':0,'data':{'items':[],'has_more':False}})
    c,_=http_remote(monkeypatch,handler)
    if succeed:
        assert c.request('GET','/bitable/v1/apps')['items']==[]
    else:
        with pytest.raises(shared.FeishuError):c.request('GET','/bitable/v1/apps')
    assert len(calls)==2
    c.close()


def test_business_error_code_and_nonjson_http_error_are_not_retried(monkeypatch):
    import httpx
    from app.services import feishu_client as shared
    responses=[httpx.Response(400,json={'code':1254003,'msg':'invalid table'}),httpx.Response(404,text='not found')]
    calls=[]
    def handler(request):
        calls.append(request);return responses.pop(0)
    c,_=http_remote(monkeypatch,handler)
    with pytest.raises(shared.FeishuError) as caught:c.request('GET','/bitable/v1/apps')
    assert caught.value.code==1254003 and len(calls)==1
    with pytest.raises(shared.FeishuError,match='非 JSON'):c.request('PATCH','/bitable/v1/apps')
    assert len(calls)==2
    c.close()


def test_record_pagination_uses_shared_dedicated_client_at_500_rows(monkeypatch):
    import httpx
    calls=[]
    def handler(request):
        calls.append(request)
        assert request.url.params['page_size']=='500'
        value=({'items':[{'record_id':'a','fields':{'金额':1}}],'has_more':True,'page_token':'next','total':2}
            if len(calls)==1 else {'items':[{'record_id':'b','fields':{}}],'has_more':False,'total':2})
        return httpx.Response(200,json={'code':0,'data':value})
    c,created=http_remote(monkeypatch,handler)
    assert [r['record_id'] for r in c.records('t')]==['a','b']
    assert calls[1].url.params['page_token']=='next' and len(created)==1
    c.close()


@pytest.mark.parametrize('pages,error',[
    ([{'items':[]}],'metadata'),
    ([{'items':[{'record_id':'a'}],'has_more':True}],'token'),
    ([{'items':[{'record_id':'a'}],'has_more':True,'page_token':'again'},
      {'items':[{'record_id':'b'}],'has_more':True,'page_token':'again'}],'token'),
    ([{'items':[{'record_id':'a'}],'has_more':True,'page_token':'next'},
      {'items':[{'record_id':'a'}],'has_more':False}],'identity'),
    ([{'items':[{'record_id':'a'}],'has_more':False,'total':2}],'total_mismatch'),
])
def test_dedicated_records_refuses_incomplete_or_duplicate_pagination(pages,error):
    from app.services import feishu_client as shared
    c=client();c.request=lambda *a,**kw:pages.pop(0)
    with pytest.raises(shared.FeishuError,match=error):c.records('t')


def test_official_empty_record_response_and_context_close(monkeypatch):
    import httpx
    c,created=http_remote(monkeypatch,lambda request:httpx.Response(200,
        json={'code':0,'data':{'items':None,'total':0,'has_more':False}}))
    with c:assert c.records('t')==[]
    assert created[0].is_closed


def test_adapter_close_covers_all_created_clients_even_if_one_close_raises():
    from app.services.unified_finance_adapter import UnifiedFinanceFeishuAdapter
    adapter=UnifiedFinanceFeishuAdapter(None)
    first=adapter.client({},lambda state:None);second=adapter.client({},lambda state:None)
    called=[]
    def fail():called.append('first');raise OSError('close failed')
    first.close=fail;second.close=lambda:called.append('second')
    with pytest.raises(OSError):adapter.close()
    assert called==['first','second']
    adapter.close()
    with pytest.raises(RuntimeError,match='adapter_closed'):adapter.client({},lambda state:None)
