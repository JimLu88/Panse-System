from pathlib import Path
import sys
from types import SimpleNamespace
from datetime import date
import pytest
from fastapi import HTTPException, Response
from sqlalchemy import select
from app.api.customer_history import C, M, R, permitted, search, messages, Search, History
from app.models.order import Order
from app import page_permissions
sys.path.insert(0,str(Path(__file__).resolve().parents[2]/'scripts'))
import customer_archive as ingest

admin=SimpleNamespace(role='admin',page_perms=None)
number='1234567890123456789'


@pytest.fixture
def sample(db_session):
    db=db_session
    a=ingest.Archive()
    for speaker,body in [('客户','要定制 0.68 米'),('客服','好的'),('客户','订单号：'+number)]:
        a.add('demo','客人甲',speaker,'2025-12-13 10:00:00',body)
    a.add('demo','客人乙','方向待核','', '100%')
    a.finalize()
    db.add_all(C(peer=p,nickname=n) for p,n in a.names.items())
    db.add_all(M(**dict(x,day=date.fromisoformat(x['day']) if x['day'] else None)) for x in a.rows)
    db.add_all(R(peer=p,number=n,evidence=e) for p,n,e in a.refs)
    db.add(Order(order_no=number,shop='畔色木作',platform='淘宝',customer_name='测试',customer_address='示例'))
    db.commit()
    return db


@pytest.mark.parametrize('args,count',[
    ({'nickname':'甲'},3),({'keyword':'定制'},1),({'number':number},3),
    ({'start':'2025-12-13','end':'2025-12-13'},3),({'keyword':'%'},1),
    ({'number':number,'nickname':'乙'},0),({'start':'2025-12-14'},0)])
def test_search(sample,args,count):
    assert search(Search(**args),sample,admin)['messages']==count


def test_timeline(sample):
    query=History(peer=ingest.digest('431991266|客人甲'))
    got=messages(query,sample,admin)
    assert [x['speaker'] for x in got['messages']]==['客户','客服','客户']
    assert got['messages'][1]['label']=='简短回应'
    assert got['orders'][0]['address']=='已隐藏'
    query.reveal=True
    assert messages(query,sample,admin)['orders'][0]['address']=='示例'
    sub=SimpleNamespace(role='operator',page_perms=['customer-history'])
    assert 'address' not in messages(query,sample,sub)['orders'][0]
    sample.add(R(peer='a'*64,number=number,evidence='mention'))
    sample.commit()
    assert not messages(query,sample,admin)['orders'][0]['matched']


@pytest.mark.parametrize('perms',[None,[],['customer-followup'],['orders']])
def test_isolation(perms):
    assert page_permissions.perm_for_path('/api/customer-history/search')=='customer-history'
    with pytest.raises(HTTPException):
        permitted(Response(),SimpleNamespace(role='operator',page_perms=perms))


def test_daily():
    assert ingest.shift('2026-12-12')==ingest.MAIN
    assert ingest.shift('2026-12-13')=='鹭鸶'
    packet={'day':'2025-12-13','staff':ingest.MAIN,'rows':[dict(name='甲',end=True,total=1)],
            'archive':[[dict(date='2025-12-13',at='10:30:42',author=ingest.MAIN,text='好的',image=False)]]}
    a=ingest.Archive()
    ingest.daily(a,packet,packet)
    assert a.rows[0]['speaker']=='客服'
    packet['staff']='鹭鸶'
    with pytest.raises(ValueError):
        ingest.daily(a,packet,packet)


def test_provenance():
    a=ingest.Archive()
    for source in ['A','A','B']:
        a.add(source,'测试','客户','2026-10-1822:01:39','\\.\n订单号：'+number)
    assert len(a.rows)==2 and a.duplicates==1
    assert a.rows[0]['day']=='2026-10-18'
    assert a.rows[0]['clock']=='22:01:39'
    assert a.rows[0]['body'] not in '\n'.join(ingest.copy_lines('incoming',a.rows))


def test_ocr(tmp_path):
    (tmp_path/'chat_history_raw.csv').write_text(
        'n,t,h\n甲,甲-->tb697331180593,1\n甲,2026-11-1212:30:22,2\n甲,做680,3\n'
        '甲,tb697331180593:员工2026-11-12 12:33:00,4\n甲,确认了,5\n乙,没有时间,6\n',encoding='utf8')
    (tmp_path/'chat_history_pages.jsonl').write_text('',encoding='utf8')
    a=ingest.Archive()
    ingest.ocr(a,tmp_path)
    assert [(x['speaker'],x['body'])for x in a.rows]==[('客户','做680'),('客服','确认了'),('方向待核','没有时间')]


def test_order_card():
    from app.api.customer_history import preview
    a=ingest.Archive()
    a.add('test','示例','方向待核','','当前用户来自\n订单'+number,certain=False)
    assert list(a.refs)[0][2]=='label'
    assert '示例' not in preview('收件人：示例')
    assert '13800000000' not in preview('电话 13800000000')
