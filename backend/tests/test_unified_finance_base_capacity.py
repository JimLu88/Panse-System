"""Creation capacity includes unrelated dashboards and unresolved creates."""
from copy import deepcopy

import pytest

from app.services.unified_finance_feishu import ShadowFeishu


def remote(*, tables=79, dashboards=20):
    state={'bases':{'calculation':{'app_token':'capacity-app'}},'tables':{},'operations':{}}
    client=ShadowFeishu(None,state,lambda value:None)
    rows=[{'table_id':f'tbl{n}','name':f'外来表{n}'} for n in range(tables)]
    reads,writes=[],[]
    def page_all(path):
        reads.append(path)
        assert path.endswith('/tables')
        return deepcopy(rows)
    def request(method,path,**kwargs):
        if method=='GET' and path.endswith('/dashboards'):
            reads.append(path)
            return {'has_more':dashboards>1,'total':dashboards}
        writes.append((method,path))
        assert method=='POST' and path.endswith('/tables/batch_create')
        for spec in kwargs['json']['tables']:
            rows.append({'table_id':f'tbl-created-{len(rows)}','name':spec['name']})
        return {}
    client.page_all=page_all;client.request=request
    spec={'key':'new-table','name':'新核对表','fields':[]}
    return client,rows,reads,writes,spec


@pytest.mark.parametrize('dashboards,allowed',[(20,True),(21,False)])
def test_foreign_dashboards_can_exceed_combined_limit_below_table_budget(dashboards,allowed):
    client,rows,reads,writes,spec=remote(dashboards=dashboards)
    if allowed:
        client.ensure_tables('calculation',[spec])
        assert len(rows)==80 and len(writes)==1
    else:
        with pytest.raises(ValueError,match='table_dashboard_limit_exceeded'):
            client.ensure_tables('calculation',[spec])
        assert len(rows)==79 and not writes and not client.state['tables']
    assert len([path for path in reads if path.endswith('/dashboards')])==1


@pytest.mark.parametrize('confirmed_by',[None,'name','table_id'])
def test_unknown_create_reserves_capacity_without_counting_exact_readback_twice(confirmed_by):
    client,rows,reads,writes,spec=remote(dashboards=0)
    claim={'app_token':'capacity-app','name':'尚未读到的占位表','status':'claimed'}
    if confirmed_by=='name':
        claim['name']=rows[0]['name']
    elif confirmed_by=='table_id':
        claim.update(name=rows[0]['name'],table_id=rows[0]['table_id'])
    client.state['tables']['other-pending-create']=claim
    if confirmed_by:
        client.ensure_tables('calculation',[spec])
        assert len(rows)==80 and len(writes)==1
    else:
        with pytest.raises(ValueError,match='capacity_budget_exceeded'):
            client.ensure_tables('calculation',[spec])
        assert not writes and len(rows)==79


def test_dashboard_read_failure_blocks_creation_and_cannot_be_assumed_zero():
    client,rows,reads,writes,spec=remote()
    original=client.request
    def unreadable(method,path,**kwargs):
        if method=='GET' and path.endswith('/dashboards'):
            raise TimeoutError('dashboard listing unavailable')
        return original(method,path,**kwargs)
    client.request=unreadable
    with pytest.raises(TimeoutError,match='dashboard listing unavailable'):
        client.ensure_tables('calculation',[spec])
    assert not writes and not client.state['tables'] and len(rows)==79


@pytest.mark.parametrize('response',[{'has_more':False},{'total':None},{'total':False},
    {'total':'0'},{'total':-1},{'total':0.0}])
def test_missing_or_invalid_dashboard_total_is_not_assumed_zero(response):
    client,rows,reads,writes,spec=remote()
    original=client.request
    client.request=lambda method,path,**kwargs: (deepcopy(response)
        if method=='GET' and path.endswith('/dashboards') else original(method,path,**kwargs))
    with pytest.raises(ValueError,match='dashboard_total_unverified'):
        client.ensure_tables('calculation',[spec])
    assert not writes and not client.state['tables'] and len(rows)==79


def test_existing_table_readback_does_not_require_dashboard_access():
    client,rows,reads,writes,spec=remote()
    spec['name']=rows[0]['name']
    client.ensure_tables('calculation',[spec])
    assert client.state['tables'][spec['key']]['table_id']==rows[0]['table_id']
    assert not writes and all(path.endswith('/tables') for path in reads)
