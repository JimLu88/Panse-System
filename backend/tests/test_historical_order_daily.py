import base64
import csv
import hashlib
import io
from datetime import date
from decimal import Decimal
from unittest.mock import Mock

import pytest
from app.models.order import Order, OrderDetail
from app.models.field_change import FieldChange
from app.services import historical_order_daily as daily, historical_order_reconcile as core


def csv_bytes(rows):
    out = io.StringIO(); writer = csv.DictWriter(out, fieldnames=rows[0]); writer.writeheader(); writer.writerows(rows)
    return out.getvalue().encode('gb18030')


def fixture():
    scope = {'day':'2026-12-02','start':'2026-06-01','end':'2026-06-30','shop_name':'畔色木作','shop_id':'431991266'}
    master = csv_bytes([{'订单编号':"'5120883613466173618",'订单状态':'交易成功','订单创建时间':'2026-06-18 00:01:00',
                        '店铺Id':'','店铺名称':'畔色木作','打款商家金额':'100.00元','确认收货时间':'2026-08-01 10:00:00'}])
    items = csv_bytes([{'主订单编号':"'5120883613466173618",'子订单编号':"'5120883613466173619",'订单状态':'交易成功','订单创建时间':'2026-06-18 00:01:00'}])
    raw = {'_orders.csv':master,'_items.csv':items}
    receipt = {'key':daily.scope_key(scope),'scope':scope,'status':'downloaded','rows':1,
               'official_applied_at':'2026-12-02 00:01:00',
               'files':[{'name':k,'bytes':len(v),'sha256':hashlib.sha256(v).hexdigest()} for k,v in raw.items()],
               'content':{k:base64.b64encode(v).decode() for k,v in raw.items()}}
    return scope, receipt


def seed(db):
    order = Order(order_no='5120883613466173618',platform='淘宝',shop='畔色木作',order_date=date(2026,6,18),status='paid',qty=7,paid_amount=Decimal('120'),refund_amount=Decimal('20'))
    line = OrderDetail(order_no=order.order_no,sub_order_no='5120883613466173619',source='import',line_status='paid',qty=7, factory_no=999,factory_delivery_state='sent',factory_delivery_message_id='preserve')
    db.add_all([order,line]); db.commit()
    return order,line


def test_calendar_scope_contiguous_and_bounded():
    ranges = daily.scopes(date(2026,12,2),date(2026,1,1))
    assert ranges[0]['start']=='2026-01-01' and ranges[-1]['end']=='2026-09-03'
    from datetime import timedelta
    for i,r in enumerate(ranges):
        assert (date.fromisoformat(r['end'])-date.fromisoformat(r['start'])).days <=89
        if i: assert date.fromisoformat(r['start']) == date.fromisoformat(ranges[i-1]['end'])+timedelta(days=1)


def test_master_child_and_audit_without_production_mutation(db_session):
    db=db_session; order,line=seed(db); scope,receipt=fixture()
    result=daily.import_bundle(db,scope,receipt); db.commit()
    assert order.status==line.line_status=='signed'
    assert (order.qty,line.qty,line.factory_no,line.factory_delivery_state,line.factory_delivery_message_id)==(7,7,999,'sent','preserve')
    assert (order.paid_amount,order.refund_amount)==(Decimal('120'),Decimal('20'))
    assert result['children']['changed']==1 and result['days']==['2026-06-18']
    assert daily.import_bundle(db,scope,receipt)['changed_orders']==0


def test_parent_human_aftersales_also_protects_children(db_session):
    order,line=seed(db_session); order.status='aftersales'
    db_session.add(FieldChange(table_name='orders',row_pk=order.order_no,field='status',source='manual'));db_session.commit()
    result=daily.import_bundle(db_session,*fixture())
    assert order.status=='aftersales' and line.line_status=='paid'
    assert result['children']['held'][0]['reason']=='human_child_status_lock'


def test_legacy_erp_shop_label_joins_official_identity_without_changing_tax_label(db_session):
    order,line=seed(db_session);order.shop='畔色店';db_session.commit()
    result=daily.import_bundle(db_session,*fixture())
    assert order.status==line.line_status=='signed'
    assert order.shop=='畔色店' and result['changed_orders']==1


def test_other_shop_is_never_inferred_from_matching_number(db_session):
    order,line=seed(db_session);order.shop='孚格店';db_session.commit()
    result=daily.import_bundle(db_session,*fixture())
    assert order.status==line.line_status=='paid'
    assert result['held'][0]['reason']=='erp_shop_mismatch'


def test_hash_and_scope_fail_before_writes(db_session):
    order,line=seed(db_session); scope,receipt=fixture();receipt['files'][0]['sha256']='bad'
    with pytest.raises(ValueError,match='hash'):daily.import_bundle(db_session,scope,receipt)
    assert order.status==line.line_status=='paid'


def test_later_owned_amount_updates_but_manual_amount_never_does(db_session):
    order,line=seed(db_session); scope,receipt=fixture(); payload,_=daily.decode_bundle(scope,receipt)
    core.reconcile_in_session(db_session,payload,True,core.reconcile_in_session(db_session,payload))
    payload['observed_at']='2026-12-03T00:01:00+08:00';payload['rows'][0]['shop_received_amount']='101.00'
    core.reconcile_in_session(db_session,payload,True,core.reconcile_in_session(db_session,payload))
    assert order.shop_received_amount==Decimal('101')
    order.shop_received_amount=Decimal('88');db_session.commit()
    payload['observed_at']='2026-12-04T00:01:00+08:00';payload['rows'][0]['shop_received_amount']='102.00'
    core.reconcile_in_session(db_session,payload,True,core.reconcile_in_session(db_session,payload))
    assert order.shop_received_amount==Decimal('88')


def test_stale_snapshot_cannot_rollback(db_session):
    order,_=seed(db_session); payload,_=daily.decode_bundle(*fixture())
    core.reconcile_in_session(db_session,payload,True,core.reconcile_in_session(db_session,payload))
    payload['observed_at']='2026-12-01T10:00:00+08:00';payload['rows'][0]['status']='paid'
    assert core.reconcile_in_session(db_session,payload)['changed_orders']==0 and order.status=='signed'


def test_unchanged_new_child_snapshot_blocks_older_different_status(db_session):
    order,line=seed(db_session)
    payload,items=daily.decode_bundle(*fixture())
    line.line_status='signed'; db_session.commit()
    assert daily.reconcile_items(db_session,payload,items)['changed']==0
    payload['observed_at']='2026-12-01T10:00:00+08:00';items[0]['status']='paid'
    result=daily.reconcile_items(db_session,payload,items)
    assert line.line_status=='signed' and result['held'][0]['reason']=='stale_child_source'


def test_successful_scope_not_reexported_and_only_failed_projection_retried(db_session,monkeypatch):
    from app.services import web_agent_service as web, sales_rollup_service as sales, reconciliation_service as recon
    from app.services import factory_dispatch_feishu_service as factory, fulfillment_deadlines as urgent
    scope,_=fixture(); state={'day':scope['day'],'segments':{daily.scope_key(scope):{'scope':scope,'import':{'rows':1,'days':['2026-06-18'],'order_nos':['5120883613466173618'],'held':[]}}},'projections':{}}
    daily.save(db_session,state);db_session.commit()
    post=Mock(side_effect=AssertionError('must not export'));monkeypatch.setattr(web,'_post',post)
    roll=Mock(return_value=1);monkeypatch.setattr(sales,'rollup_day',roll)
    finance=Mock(return_value={});monkeypatch.setattr(recon,'run_all',finance)
    monkeypatch.setattr(factory,'get_sync_settings',lambda db:{'auto_enabled':True})
    sync=Mock(side_effect=[{'ok':False,'errors':['network']},{'ok':True}]);monkeypatch.setattr(factory,'sync',sync)
    monkeypatch.setattr(urgent,'refresh_reminder',lambda db,notify:{'orders':0})
    first=daily.run_daily(db_session,day=date(2026,12,2));assert not first['done']
    second=daily.run_daily(db_session,day=date(2026,12,2));assert second['done']
    assert roll.call_count==finance.call_count==1 and sync.call_count==2
    assert sync.call_args.kwargs['existing_only'] is True and sync.call_args.kwargs['include_images'] is False


def test_order_pull_resumes_history_when_daily_report_already_fresh(db_session,monkeypatch):
    from datetime import datetime
    from app.services import agent_ingest_service as ingest, web_agent_service as web
    ingest._save_json(db_session,ingest.KEY_STATE,{'taobao_report':datetime.now().isoformat()})
    db_session.commit()
    monkeypatch.setattr(web,'ensure_online',lambda db,**kw:{'online':True})
    monkeypatch.setattr(web,'list_tasks',lambda db:{'tasks':[]})
    monkeypatch.setattr(web,'request_stop',lambda db,**kw:{'ok':True})
    run=Mock(side_effect=AssertionError('fresh daily report must not export again'))
    monkeypatch.setattr(web,'run_task',run)
    monkeypatch.setattr(ingest,'run_ingest',lambda db,**kw:{'scanned':0,'imported':0,'pending':0,'errors':0,'files':[]})
    monkeypatch.setattr(ingest,'pending_shipping_password_files',lambda db,**kw:[])
    history=Mock(return_value={'done':True});monkeypatch.setattr(daily,'run_daily',history)
    result=ingest._orchestrate_locked(db_session,orders_only=True,quiet=True)
    assert result['historical_orders']['done'] is True
    history.assert_called_once_with(db_session);run.assert_not_called()
