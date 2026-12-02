import copy
import pytest
from app.services.unified_finance_rolling import RollingShadowFeishu


def client(binding):
    state={'tables':{'t':{'app_token':'b','table_id':'t'}},'current_views':copy.deepcopy(binding)}
    writes=[];reads=[]
    value=RollingShadowFeishu(None,state,lambda s:writes.append(copy.deepcopy(s)),archive_check=lambda b:None)
    def page(path):
        reads.append(path)
        return [{'view_name':'当前核对','view_id':'v'}]
    value.page_all=page
    return value,writes,reads


def test_existing_view_is_still_read_but_does_not_write_unchanged_checkpoint():
    c,writes,reads=client({'t:当前核对':{'state':'created','view_id':'v'}})
    assert c.named_view('t','当前核对')['view_id']=='v'
    assert len(reads)==1 and not writes


@pytest.mark.parametrize('binding',[{}, {'t:当前核对':{'state':'claimed'}}])
def test_newly_observed_or_unknown_view_is_durably_adopted(binding):
    c,writes,reads=client(binding)
    c.named_view('t','当前核对')
    assert len(reads)==len(writes)==1
    assert writes[0]['current_views']['t:当前核对']=={'state':'created','view_id':'v'}


def test_changed_remote_view_identity_cannot_pass_cached_binding():
    c,writes,reads=client({'t:当前核对':{'state':'created','view_id':'foreign'}})
    with pytest.raises(ValueError,match='owned_view_identity_changed'):
        c.named_view('t','当前核对')
    assert len(reads)==1 and not writes
