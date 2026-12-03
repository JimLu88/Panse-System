"""Concurrent reads preserve exact rows, fresh barriers and single-writer rules."""
import threading
from collections import Counter

import httpx
import pytest

from app.services import unified_finance_feishu as f
from app.services.unified_finance_adapter import UnifiedFinanceFeishuAdapter


@pytest.mark.parametrize('workers',[1,3])
def test_invalid_read_token_refreshes_on_owner_once_and_replays_reads_only(monkeypatch,workers):
    owner=threading.get_ident();token=['old'];refreshes=[];methods=[]
    original=httpx.Client
    def headers(db):
        assert threading.get_ident()==owner and db=='owner'
        return {'Authorization':'Bearer '+token[0]}
    def refresh(db,*,force=False):
        assert threading.get_ident()==owner and db=='owner' and force
        refreshes.append(True);token[0]='new';return 'new'
    def respond(request):
        methods.append(request.method)
        if request.headers['Authorization']=='Bearer old':
            return httpx.Response(200,json={'code':99991663,'msg':'invalid access token'})
        return httpx.Response(200,json={'code':0,'data':{'value':request.url.path}})
    monkeypatch.setattr(f.fc,'_headers',headers)
    monkeypatch.setattr(f.fc,'get_tenant_access_token',refresh)
    monkeypatch.setattr(f.httpx,'Client',lambda **kw:original(transport=httpx.MockTransport(respond),**kw))
    with f.ShadowFeishu('owner',{},lambda *_:pytest.fail('read checkpoint')) as c:
        c.read_concurrency=workers
        result=list(c.read_many(['a','b','c','d'],lambda reader,key:reader.request('GET','/'+key)))
    assert [key for key,_ in result]==['a','b','c','d']
    assert refreshes==[True] and set(methods)=={'GET'}


@pytest.mark.parametrize('workers',[1,3])
def test_invalid_token_second_read_failure_remains_bounded(monkeypatch,workers):
    original=httpx.Client;requests=[];refreshes=[];owner=threading.get_ident()
    monkeypatch.setattr(f.fc,'_headers',lambda db:{'Authorization':'Bearer test'})
    def refresh(db,*,force=False):
        assert threading.get_ident()==owner and db=='owner' and force
        refreshes.append(True)
    def respond(request):
        requests.append(request.method)
        return httpx.Response(200,json={'code':99991663,'msg':'invalid access token'})
    monkeypatch.setattr(f.fc,'get_tenant_access_token',refresh)
    monkeypatch.setattr(f.httpx,'Client',lambda **kw:original(transport=httpx.MockTransport(respond),**kw))
    with f.ShadowFeishu('owner',{},lambda *_:None) as c:
        c.read_concurrency=workers
        with pytest.raises(f.fc.FeishuError) as error:
            list(c.read_many(['a'],lambda reader,key:reader.request('GET','/'+key)))
    assert error.value.code==99991663 and requests==['GET','GET'] and refreshes==[True]


def test_invalid_token_write_is_never_replayed_or_refreshed(monkeypatch):
    original=httpx.Client;requests=[]
    monkeypatch.setattr(f.fc,'_headers',lambda db:{'Authorization':'Bearer test'})
    monkeypatch.setattr(f.fc,'get_tenant_access_token',lambda *a,**kw:pytest.fail('write refresh'))
    def respond(request):
        requests.append(request.method)
        return httpx.Response(200,json={'code':99991663,'msg':'invalid access token'})
    monkeypatch.setattr(f.httpx,'Client',lambda **kw:original(transport=httpx.MockTransport(respond),**kw))
    with f.ShadowFeishu('owner',{},lambda *_:None) as c:
        with pytest.raises(f.fc.FeishuError):c.request('POST','/update',json={'value':1})
    assert requests==['POST']


@pytest.fixture
def remote(monkeypatch):
    owner=threading.get_ident();clients=[];requests=[];version=[1]
    original=httpx.Client
    def credentials(db):
        assert threading.get_ident()==owner and db=='owner-session'
        return {'Authorization':'Bearer test-only'}
    monkeypatch.setattr(f.fc,'_headers',credentials)
    def respond(request):
        assert request.method=='GET'
        assert request.headers['Authorization']=='Bearer test-only'
        requests.append(request.url.path)
        if request.url.path.endswith('/fields'):
            data={'items':[{'field_name':'金额','type':2,'field_id':'amount'}],'has_more':False}
        else:
            data={'items':[{'record_id':'r','fields':{'记录编号':'current:item','批次':'current','金额':version[0]}}],
                  'has_more':False,'total':1}
        return httpx.Response(200,json={'code':0,'data':data})
    def factory(**kwargs):
        client=original(transport=httpx.MockTransport(respond),**kwargs);clients.append(client);return client
    monkeypatch.setattr(f.httpx,'Client',factory)
    state={'tables':{str(i):{'table_id':str(i),'app_token':'test'} for i in range(12)}}
    client=f.ShadowFeishu('owner-session',state,lambda *_:pytest.fail('reader checkpointed'))
    client.read_concurrency=3
    yield client,clients,requests,version
    client.close()


def test_parallel_barrier_is_bounded_ordered_and_does_not_share_database(remote):
    client,clients,requests,_=remote
    barrier=threading.Barrier(3);lock=threading.Lock();active=0;peak=0
    def read(reader,key):
        nonlocal active,peak
        assert reader.db is None
        with lock:active+=1;peak=max(peak,active)
        if int(key)<3:barrier.wait(timeout=5)
        result=reader.records(key)
        with lock:active-=1
        return result
    result=list(client.read_many(map(str,range(12)),read))
    assert [k for k,_ in result]==list(map(str,range(12)))
    assert peak==3 and len(requests)==12 and len(clients)==3
    assert all(c.is_closed for c in clients)


def test_each_barrier_reads_new_values_instead_of_cached_results(remote):
    client,clients,requests,version=remote
    first=dict(client.read_many(['0'],lambda reader,key:reader.records(key)))
    version[0]=2
    second=dict(client.read_many(['0'],lambda reader,key:reader.records(key)))
    assert first['0'][0]['fields']['金额']==1
    assert second['0'][0]['fields']['金额']==2 and len(requests)==2
    assert all(c.is_closed for c in clients)


@pytest.mark.parametrize('method',['POST','PATCH','PUT','DELETE'])
def test_mutations_are_rejected_before_http(remote,method):
    client,clients,requests,_=remote
    with pytest.raises(ValueError,match='read_barrier_get_only'):
        list(client.read_many(['0'],lambda reader,key:reader.request(method,reader.table_path(key))))
    assert requests==[] and all(c.is_closed for c in clients)


def test_failure_propagates_and_remaining_read_clients_close(remote):
    client,clients,_,_=remote
    def read(reader,key):
        result=reader.records(key)
        if key=='0':raise ValueError('bad_remote_row')
        return result
    with pytest.raises(ValueError,match='bad_remote_row'):
        list(client.read_many(map(str,range(12)),read))
    assert all(c.is_closed for c in clients)


def test_early_close_does_not_prefetch_all_tables_or_leak_clients(remote):
    client,clients,requests,_=remote
    result=client.read_many(map(str,range(12)),lambda reader,key:reader.records(key))
    next(result);result.close()
    assert len(requests)<=3 and all(c.is_closed for c in clients)


def test_parallel_result_readback_still_rejects_amount_and_row_set_changes(remote):
    client,_,_,version=remote;adapter=UnifiedFinanceFeishuAdapter(None)
    wanted=[{'记录编号':'current:item','批次':'current','金额':1}]
    def read(reader,key):return adapter._readback(reader,key,wanted,'current')
    assert dict(client.read_many(['0'],read))['0']==wanted
    version[0]=2
    with pytest.raises(ValueError,match='external_amount_readback_mismatch'):
        dict(client.read_many(['0'],read))
    wanted.clear()
    with pytest.raises(ValueError,match='external_row_set_mismatch'):
        dict(client.read_many(['0'],read))


def test_serial_transport_keeps_test_and_custom_reader_contracts():
    client=f.ShadowFeishu(None,{},lambda *_:None)
    assert list(client.read_many([1,2],lambda reader,key:(reader is client,key)))==[(1,(True,1)),(2,(True,2))]
    client.read_concurrency=4
    with pytest.raises(ValueError,match='invalid_finance_read_concurrency'):
        list(client.read_many([1],lambda *_:None))


def prefetched_workspace(remote):
    from app.services.unified_finance_rolling import RollingShadowFeishu,ownership
    client,_,_,_=remote
    values={'记录编号':'current:item','批次':'current','金额':1}
    state=client.state
    state['rolling']={k:{'rows':{'item':ownership('r',values,1)},'pending':None} for k in state['tables']}
    rolling=RollingShadowFeishu('owner-session',state,lambda *_:pytest.fail('unchanged rows checkpointed'),archive_check=lambda _:None)
    rolling.working_set=True;rolling.write_batch_id=2;rolling.read_concurrency=3
    return rolling,{k:[dict(values)] for k in state['tables']}


def test_incremental_prefetch_reads_each_table_once_and_does_not_write_unchanged_rows(remote):
    from app.services.unified_finance_sharding import append_sets
    rolling,values=prefetched_workspace(remote)
    assert list(append_sets(rolling,values))==list(values)
    _,clients,requests,_=remote
    assert len(requests)==len(values) and all(c.is_closed for c in clients)


def test_prefetched_controlled_edit_still_blocks_and_closes_readers(remote):
    from app.services.unified_finance_sharding import append_sets
    rolling,values=prefetched_workspace(remote)
    remote[3][0]=2
    with pytest.raises(ValueError,match='rolling_controlled_value_changed'):
        list(append_sets(rolling,values))
    assert all(c.is_closed for c in remote[1])


def test_prefetch_stops_after_first_consumed_table_when_caller_fails(remote):
    from app.services.unified_finance_sharding import append_sets
    rolling,values=prefetched_workspace(remote)
    writes=append_sets(rolling,values)
    assert next(writes)=='0'
    writes.close()
    assert len(remote[2])<=3 and all(c.is_closed for c in remote[1])
