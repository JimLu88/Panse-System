"""Real note processing with GET reader threads and single-owner SQL writes."""
import threading

import httpx
import pytest
from sqlalchemy import select

from app.models.unified_finance import UnifiedFinanceNote
from app.services import unified_finance_feishu as feishu
from app.services import unified_finance_notes as notes
from tests.test_unified_finance_notes import prepare


@pytest.mark.parametrize('failure',[False,True])
@pytest.mark.parametrize('one_shot_selection',[False,True])
def test_parallel_notes_preserve_order_and_rollback_on_later_read_failure(finance_db_session,monkeypatch,failure,one_shot_selection):
    db=finance_db_session;_,batch=prepare(db);owner=threading.get_ident()
    keys=['a','b','c','d'];clients=[];requested=[];saved=[]
    monkeypatch.setattr(notes.catalog,'get_catalog',lambda:{'tables':[
        {'table_key':key,'dataset':'input_components'} for key in keys],'support_tables':[]})
    monkeypatch.setattr(notes.catalog,'can_write_note',lambda key:True)
    original_save=notes.save_note
    def save(*args,**kwargs):
        assert threading.get_ident()==owner
        saved.append(kwargs['note'])
        return original_save(*args,**kwargs)
    monkeypatch.setattr(notes,'save_note',save)
    def headers(session):
        assert session is db and threading.get_ident()==owner
        return {'Authorization':'Bearer test-only'}
    monkeypatch.setattr(feishu.fc,'_headers',headers)
    def respond(request):
        assert request.method=='GET' and threading.get_ident()!=owner
        assert '你的备注' in request.url.params['field_names']
        key=request.url.path.split('/tables/')[1].split('/')[0];requested.append(key)
        if failure and key=='b':
            return httpx.Response(200,json={'code':999,'msg':'test-late-read-failure'})
        return httpx.Response(200,json={'code':0,'data':{'has_more':False,'total':1,'items':[
            {'record_id':key+'1','fields':{'记录编号':'current:input_components:reserve:1',
                '批次':'current','你的备注':'AI软件订阅'}}]}})
    original_client=httpx.Client
    def factory(**kwargs):
        client=original_client(transport=httpx.MockTransport(respond),**kwargs);clients.append(client);return client
    monkeypatch.setattr(feishu.httpx,'Client',factory)
    state={'tables':{key:{'table_id':key,'app_token':'test'} for key in keys},
        'rolling':{key:{'rows':{'input_components:reserve:1':{'record_id':key+'1',
            'batch_id':batch.id,'record_batch_id':'current'}}} for key in keys}}
    with feishu.ShadowFeishu(db,state,lambda *_:pytest.fail('reader checkpointed')) as client:
        client.read_concurrency=3
        selection=iter(keys) if one_shot_selection else None
        if failure:
            with pytest.raises(feishu.fc.FeishuError,match='test-late-read-failure'):
                notes.pull_feishu_notes(db,client,batch_id=batch.id,remote_batch_id='current',records_reader=client.notes_records,table_keys=selection)
            assert saved==['AI软件订阅']
            db.rollback()
            assert list(db.scalars(select(UnifiedFinanceNote)))==[]
        else:
            result=notes.pull_feishu_notes(db,client,batch_id=batch.id,remote_batch_id='current',records_reader=client.notes_records,table_keys=selection)
            assert result['imported']==1 and result['unchanged']==3 and not result['conflicts']
            assert saved==['AI软件订阅'] and len(list(db.scalars(select(UnifiedFinanceNote))))==1
    assert len(clients)==3 and all(c.is_closed for c in clients)
    assert set(requested)<=set(keys)
