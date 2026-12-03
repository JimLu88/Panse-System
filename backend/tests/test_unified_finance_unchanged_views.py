from copy import deepcopy
import pytest
from tests.test_unified_finance_integration_review import ViewRemote


def test_unchanged_view_is_freshly_read_without_writing_and_later_edits_are_repaired():
    remote=ViewRemote();client=remote.client;calls=[];original=client.request
    def request(method,path,**kwargs):
        calls.append(method);return original(method,path,**kwargs)
    client.request=request
    client.fixed_view('monthly',1,year=2026,visible_fields={'月份'})
    calls.clear()
    client.fixed_view('monthly',1,year=2026,visible_fields={'月份'})
    assert calls==['GET']
    view=next(iter(remote.views.values()))
    view['property']['hidden_fields']=[]
    calls.clear();client.fixed_view('monthly',1,year=2026,visible_fields={'月份'})
    assert calls==['GET','PATCH','GET']
    view['property']['filter_info']['conditions'].pop()
    calls.clear();client.fixed_view('monthly',1,year=2026,visible_fields={'月份'})
    assert calls==['GET','PATCH','GET']


@pytest.mark.parametrize('bad',['null','filter','visibility'])
def test_ignored_patch_cannot_pass_even_after_a_preceding_success(bad):
    remote=ViewRemote();client=remote.client
    client.fixed_view('monthly',1,year=2026,visible_fields={'月份'})
    original=client.request
    def ignored(method,path,**kwargs):
        response=original(method,path,**kwargs)
        if method=='GET':
            if bad=='null':response['view']['property']=None
            elif bad=='filter':response['view']['property']['filter_info']['conditions']=[]
            else:response['view']['property']['hidden_fields']=[]
        return deepcopy(response)
    client.request=ignored
    with pytest.raises(ValueError,match='current_view_(filter|visibility)_readback_failed'):
        client.fixed_view('monthly',1,year=2026,visible_fields={'月份'})


def test_one_fresh_schema_can_serve_same_table_views_but_view_properties_are_still_read():
    remote=ViewRemote();client=remote.client;fields=client.fields('monthly')
    client.fields=lambda key:pytest.fail('same-table schema should be reused')
    client.fixed_view('monthly',1,year=2026,visible_fields={'月份'},field_metadata=fields)
    view=next(iter(remote.views.values()))
    view['property']['hidden_fields']=[]
    client.fixed_view('monthly',1,year=2026,visible_fields={'月份'},field_metadata=fields)
    assert view['property']['hidden_fields']
