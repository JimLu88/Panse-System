"""Partial write replies must be verified from fresh, exact, bounded reads."""
from copy import deepcopy
import pytest
from tests.test_unified_finance_rolling import Remote,row


def test_targeted_reads_split_at_100_and_accept_reordered_exact_rows():
    remote=Remote()
    remote.rows={f'r{i}':{'record_id':f'r{i}','fields':{'金额':i}} for i in range(501)}
    original=remote.client.request
    def reversed_rows(*args,**kwargs):
        response=original(*args,**kwargs);response['records'].reverse();return response
    remote.client.request=reversed_rows
    result=remote.client.records_by_ids('t',list(remote.rows))
    assert len(result)==501 and {r['record_id'] for r in result}==set(remote.rows)
    assert [len(call[2]['json']['record_ids']) for call in remote.calls]==[100]*5+[1]


@pytest.mark.parametrize('bad',['missing','duplicate','foreign','forbidden','absent','no_fields'])
def test_bad_targeted_read_never_clears_the_pending_update_and_resume_does_not_repeat_write(bad):
    remote=Remote();remote.client.append_records('t',[dict(row(1),说明='保留')]);remote.archives.add('1')
    original=remote.client.request
    def partial(method,path,**kwargs):
        response=original(method,path,**kwargs)
        if path.endswith('batch_update'):
            return {'records':deepcopy(kwargs['json']['records'])}
        if path.endswith('batch_get'):
            if bad=='missing':response['records']=[]
            elif bad=='duplicate':response['records']*=2
            elif bad=='foreign':response['records'][0]['record_id']='foreign'
            elif bad=='no_fields':response['records'][0].pop('fields')
            else:response[bad+'_record_ids']=['r1']
        return response
    remote.client.request=partial
    with pytest.raises(ValueError,match='targeted_record_readback_incomplete'):
        remote.client.append_records('t',[dict(row(2),说明='保留')])
    assert remote.state['rolling']['t']['pending'] is not None
    remote.client.request=original;calls=len(remote.calls)
    remote.client.append_records('t',[dict(row(2),说明='保留')])
    assert len(remote.calls)==calls and remote.state['rolling']['t']['pending'] is None


def test_only_changed_500_rows_are_fetched_not_whole_1200_row_table():
    remote=Remote();values=[dict(row(1,i,str(i)),说明='原件') for i in range(1200)]
    remote.client.append_records('t',values);remote.archives.add('1');remote.calls.clear()
    original=remote.client.request;reads=[]
    remote.client.records=lambda key:reads.append(key) or deepcopy(list(remote.rows.values()))
    def partial(method,path,**kwargs):
        response=original(method,path,**kwargs)
        return {'records':deepcopy(kwargs['json']['records'])} if path.endswith('batch_update') else response
    remote.client.request=partial
    values[:500]=[dict(row(2,i,str(i)),说明='原件') for i in range(500)]
    remote.client.append_records('t',values)
    assert reads==['t']
    requests=[c for c in remote.calls if c[1].endswith('batch_get')]
    assert len(requests)==5
    assert sum(len(c[2]['json']['record_ids']) for c in requests)==500
