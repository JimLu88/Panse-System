import copy
import gzip
import json

import pytest

from app.services.unified_finance_rolling import RollingShadowFeishu, archive_batch


class Remote:
    def __init__(self):
        self.rows = {}; self.calls = []; self.fail_after = False; self.fail_before = False
        self.archives = set()
        self.state = {'tables': {'t': {'table_id': 't', 'app_token': 'shadow'}}, 'operations': {}}
        self.client = RollingShadowFeishu(None, self.state, lambda s: None, archive_check=self.check_archive)
        self.client.records = lambda key: copy.deepcopy(list(self.rows.values()))
        self.client.request = self.request

    def check_archive(self, batch):
        if str(batch) not in self.archives:
            raise ValueError('archive_missing')

    def request(self, method, path, **kwargs):
        self.calls.append((method, path, copy.deepcopy(kwargs)))
        if self.fail_before:
            raise TimeoutError('unknown')
        if path.endswith('batch_get'):
            return {'records':[copy.deepcopy(self.rows[i]) for i in kwargs['json']['record_ids'] if i in self.rows]}
        out = []
        for value in kwargs['json']['records']:
            if path.endswith('batch_delete'):
                self.rows.pop(value); continue
            if path.endswith('batch_create'):
                rid = 'r'+str(len(self.rows)+1)
                self.rows[rid] = {'record_id': rid, 'fields': copy.deepcopy(value['fields'])}
            else:
                rid = value['record_id']
                self.rows[rid]['fields'].update(copy.deepcopy(value['fields']))
            out.append(copy.deepcopy(self.rows[rid]))
        if self.fail_after:
            raise TimeoutError('unknown')
        return {'records': out}


def row(batch, amount=100, name='one'):
    r = {'记录编号': f'{batch}:{name}', '批次': str(batch), '你的备注': ''}
    if amount is not None:
        r['金额'] = amount
    return r


def test_unknown_url_update_recovers_by_readback_without_replaying_write():
    r=Remote()
    first={**row(1),'链接':{'link':'https://my.feishu.cn/base/one','text':'打开表格'}}
    r.client.append_records('t',[first]);r.archives.add('1')
    second={**row(2),'链接':{'link':'https://my.feishu.cn/base/two','text':'打开表格'}}
    r.fail_after=True
    with pytest.raises(TimeoutError):r.client.append_records('t',[second])
    assert r.state['rolling']['t']['pending']
    for record in r.rows.values():record['fields']['链接']['type']='url'
    calls=len(r.calls);r.fail_after=False
    r.client.append_records('t',[second])
    assert len(r.calls)==calls
    assert r.state['rolling']['t']['pending'] is None
    third={**row(3),'链接':{'link':'https://my.feishu.cn/base/three','text':'打开表格'}}
    r.archives.add('2')
    r.client.append_records('t',[third])
    assert len(r.calls)==calls+1


def test_large_multibyte_records_are_bounded_on_create_and_update():
    from app.services.unified_finance_rolling import MAX_RECORD_PAYLOAD_BYTES
    r=Remote()
    rows=[{**row(1,name=str(i)), '详情': '玻璃😀'*1000} for i in range(80)]
    r.client.append_records('t',rows)
    assert len(r.rows)==80 and len(r.calls)>1
    r.archives.add('1')
    newer=[{**row(2,name=str(i)), '详情': '钢板😀'*1000} for i in range(80)]
    r.client.append_records('t',newer)
    for _,_,request in r.calls:
        body=json.dumps(request['json'],ensure_ascii=False,separators=(',',':')).encode()
        assert len(body)<=MAX_RECORD_PAYLOAD_BYTES
        assert len(request['json']['records'])<=500
    assert len(r.rows)==80
    assert all(v['fields']['详情']=='钢板😀'*1000 for v in r.rows.values())


def test_oversize_single_record_blocks_before_any_write():
    from app.services.unified_finance_rolling import MAX_RECORD_PAYLOAD_BYTES
    r=Remote()
    with pytest.raises(ValueError,match='record_payload_budget'):
        r.client.append_records('t',[row(1),{**row(1,name='large'),'详情':'x'*MAX_RECORD_PAYLOAD_BYTES}])
    assert not r.calls and not r.rows and not r.state['rolling']['t']['pending']


def test_large_chunk_unknown_create_adopts_without_duplicate():
    r=Remote();r.fail_after=True
    rows=[{**row(1,name=str(i)), '详情':'明细'*4000} for i in range(40)]
    with pytest.raises(TimeoutError):
        r.client.append_records('t',rows)
    created=len(r.rows)
    assert 0<created<40
    r.fail_after=False
    r.client.append_records('t',rows)
    assert len(r.rows)==40
    assert len({v['fields']['记录编号'] for v in r.rows.values()})==40


def test_daily_refresh_keeps_single_record_and_human_note():
    r=Remote(); r.client.append_records('t', [row(1)])
    r.rows['r1']['fields'].update({'你的备注':'房租', '自建列':'保留'})
    r.archives.add('1'); r.client.append_records('t', [row(2, 200)])
    assert len(r.rows)==1
    assert r.rows['r1']['fields']['你的备注']=='房租'
    assert r.rows['r1']['fields']['自建列']=='保留'
    assert r.rows['r1']['fields']['金额']==200


def test_known_amount_becoming_unknown_explicitly_clears_old_number():
    r=Remote(); r.client.append_records('t',[row(1)])
    r.archives.add('1'); r.client.append_records('t',[row(2,None)])
    assert r.rows['r1']['fields']['金额'] is None


def test_changed_controlled_value_blocks_replacement():
    r=Remote();r.client.append_records('t',[row(1)])
    r.rows['r1']['fields']['金额']=999;r.archives.add('1')
    calls=len(r.calls)
    with pytest.raises(ValueError,match='controlled_value_changed'):
        r.client.append_records('t',[row(2,200)])
    assert len(r.calls)==calls


def test_previous_version_must_be_archived_before_overwrite():
    r=Remote();r.client.append_records('t',[row(1)])
    with pytest.raises(ValueError,match='archive_missing'):
        r.client.append_records('t',[row(2,200)])
    assert r.rows['r1']['fields']['金额']==100


def test_uncertain_update_readback_adopts_without_repeating():
    r=Remote();r.client.append_records('t',[row(1)]);r.archives.add('1')
    r.fail_after=True
    with pytest.raises(TimeoutError):r.client.append_records('t',[row(2,200)])
    calls=len(r.calls);r.fail_after=False
    r.client.append_records('t',[row(2,200)])
    assert len(r.calls)==calls


def test_uncertain_create_is_recovered_across_batch_prefix_before_new_write():
    r=Remote();r.fail_after=True
    with pytest.raises(TimeoutError):r.client.append_records('t',[row(1)])
    r.fail_after=False;r.archives.add('1')
    r.client.append_records('t',[row(2,200)])
    assert len(r.rows)==1
    assert r.rows['r1']['fields']['记录编号']=='2:one'
    assert r.rows['r1']['fields']['金额']==200


def test_uncertain_create_absent_cannot_be_bypassed_by_next_batch():
    r=Remote();r.fail_before=True
    with pytest.raises(TimeoutError):r.client.append_records('t',[row(1)])
    r.fail_before=False;count=len(r.calls)
    with pytest.raises(ValueError,match='rolling_create_unknown'):
        r.client.append_records('t',[row(2,200)])
    assert len(r.calls)==count and not r.rows


def test_pre_rolling_unknown_create_also_blocks_new_batch():
    r=Remote();r.state['operations']['old']={'state':'unknown','table':'t','identities':['1:one']}
    with pytest.raises(ValueError,match='legacy_create_unknown'):
        r.client.append_records('t',[row(2,200)])
    assert not r.calls


def test_legacy_unknown_is_not_resolved_by_a_different_owned_batch():
    r=Remote();r.client.append_records('t',[row(2,200)])
    r.rows['orphan']={'record_id':'orphan','fields':row(1)}
    r.state['operations']['old']={'state':'unknown','table':'t','identities':['1:one']}
    count=len(r.calls)
    with pytest.raises(ValueError,match='legacy_create_unknown'):
        r.client.append_records('t',[row(3,300)])
    assert len(r.calls)==count and len(r.rows)==2


def test_uncertain_update_not_found_cannot_be_replayed_or_replaced():
    r=Remote();r.client.append_records('t',[row(1)]);r.archives.add('1');r.fail_before=True
    with pytest.raises(TimeoutError):r.client.append_records('t',[row(2,200)])
    calls=len(r.calls);r.fail_before=False
    for batch in (2,3):
        with pytest.raises(ValueError,match='unknown_readback_required'):
            r.client.append_records('t',[row(batch,200)])
    assert len(r.calls)==calls


def test_retired_empty_note_row_is_kept_because_a_person_can_edit_it_after_read():
    r=Remote();r.client.append_records('t',[row(1)]);r.archives.add('1')
    r.client.append_records('t',[])
    assert len(r.rows)==1 and r.state['rolling']['t']['rows']['one']['retired']
    assert not any('delete' in call[1] for call in r.calls)


def test_removed_row_with_human_note_is_retained():
    r=Remote();r.client.append_records('t',[row(1)]);r.archives.add('1')
    r.rows['r1']['fields']['你的备注']='还要核对'
    r.client.append_records('t',[])
    assert len(r.rows)==1


def test_foreign_remote_records_are_never_evicted():
    r=Remote();r.rows['foreign']={'record_id':'foreign','fields':{'内容':'人工资料'}}
    r.client.append_records('t',[])
    assert 'foreign' in r.rows and not r.calls


def test_duplicate_or_unbound_identity_is_rejected_before_write():
    for values in ([row(1),row(1)], [{'记录编号':'bad','批次':'1'}]):
        r=Remote()
        with pytest.raises(ValueError):r.client.append_records('t',values)
        assert not r.calls


def test_archive_is_readable_immutable_and_idempotent(tmp_path):
    first=archive_batch(tmp_path,1,{'source':{'amount':100},'result':{'profit':90}})
    assert archive_batch(tmp_path,1,{'source':{'amount':100},'result':{'profit':90}})==first
    with gzip.open(first['path'],'rt',encoding='utf-8') as f:assert json.load(f)['result']['profit']==90
    with pytest.raises(ValueError,match='immutable_batch_archive_changed'):
        archive_batch(tmp_path,1,{'source':{'amount':100},'result':{'profit':91}})


def test_second_batch_sends_only_changed_fields_but_keeps_complete_pending_after():
    r=Remote();rows=[dict(row(1,name=str(i)),详情='原始凭据'*50,分类='材料') for i in range(3)]
    r.client.append_records('t',rows);r.archives.add('1')
    pending=[]
    r.client.checkpoint=lambda state:pending.append(copy.deepcopy(state['rolling']['t'].get('pending')))
    next_rows=[{**value,'记录编号':'2:'+str(i),'批次':'2'} for i,value in enumerate(rows)]
    next_rows[1]['金额']=101
    r.client.append_records('t',next_rows)
    sent=r.calls[-1][2]['json']['records']
    assert [set(value['fields']) for value in sent]==[
        {'记录编号','批次'},{'记录编号','批次','金额'},{'记录编号','批次'}]
    journal=next(value for value in pending if value)
    assert all('详情' in item['after'] and '金额' in item['after'] for item in journal['items'])
    assert all('你的备注' not in item['after'] for item in journal['items'])


def test_delta_clears_removed_number_and_text_but_skips_equivalent_numeric_format():
    r=Remote();r.client.append_records('t',[dict(row(1),旧说明='待清空',不变金额=10)])
    r.rows['r1']['fields']['不变金额']='10.00'
    r.archives.add('1');r.client.append_records('t',[dict(row(2,None),不变金额=10)])
    patch=r.calls[-1][2]['json']['records'][0]['fields']
    assert patch=={'记录编号':'2:one','批次':'2','金额':None,'旧说明':None}
    assert r.rows['r1']['fields']['旧说明'] is None and r.rows['r1']['fields']['金额'] is None


def test_partial_update_response_requires_actual_complete_read_not_old_field_merge():
    r=Remote();r.client.append_records('t',[dict(row(1),详情='完整原件')]);r.archives.add('1')
    actual_request=r.client.request;reads=[]
    r.client.records=lambda key:reads.append(key) or copy.deepcopy(list(r.rows.values()))
    def partial(method,path,**kwargs):
        result=actual_request(method,path,**kwargs)
        if path.endswith('batch_get'):return result
        return {'records':copy.deepcopy(kwargs['json']['records'])}
    r.client.request=partial
    r.client.append_records('t',[dict(row(2),详情='完整原件')])
    assert len(reads)==1 and r.state['rolling']['t']['pending'] is None
    assert r.calls[-1][1].endswith('batch_get')
    assert r.state['rolling']['t']['rows']['one']['batch_id']=='2'


def test_partial_response_fallback_finds_concurrent_edit_to_unchanged_money():
    r=Remote();r.client.append_records('t',[dict(row(1),详情='原件')]);r.archives.add('1')
    actual_request=r.client.request
    def partial(method,path,**kwargs):
        result=actual_request(method,path,**kwargs)
        if path.endswith('batch_get'):return result
        r.rows['r1']['fields']['金额']=999
        return {'records':copy.deepcopy(kwargs['json']['records'])}
    r.client.request=partial
    with pytest.raises(ValueError,match='unknown_readback_required'):
        r.client.append_records('t',[dict(row(2),详情='原件')])
    assert r.state['rolling']['t']['pending']['items'][0]['after']['金额']==100


def test_delta_unknown_update_recovers_against_complete_row_without_replaying():
    r=Remote();r.client.append_records('t',[dict(row(1),详情='原件')]);r.archives.add('1')
    r.fail_after=True
    with pytest.raises(TimeoutError):r.client.append_records('t',[dict(row(2),详情='原件')])
    assert set(r.calls[-1][2]['json']['records'][0]['fields'])=={'记录编号','批次'}
    assert r.state['rolling']['t']['pending']['items'][0]['after']['金额']==100
    r.fail_after=False;count=len(r.calls)
    r.client.append_records('t',[dict(row(2),详情='原件')])
    assert len(r.calls)==count and r.state['rolling']['t']['pending'] is None


def test_delta_preserves_note_entered_after_fresh_read_and_never_sends_human_column():
    r=Remote();r.client.append_records('t',[dict(row(1),详情='原件')]);r.archives.add('1')
    original=r.client.request
    def edited_note(method,path,**kwargs):
        r.rows['r1']['fields']['你的备注']='刚补的用途'
        return original(method,path,**kwargs)
    r.client.request=edited_note
    r.client.append_records('t',[dict(row(2),详情='原件',你的备注='程序不得写入')])
    assert r.rows['r1']['fields']['你的备注']=='刚补的用途'
    assert '你的备注' not in r.calls[-1][2]['json']['records'][0]['fields']
