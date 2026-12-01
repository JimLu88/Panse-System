from datetime import date
from decimal import Decimal
from app.models.order import Order, OrderDetail
from app.services import historical_order_reconcile as core, historical_order_daily as daily


def seed(db):
    o=Order(order_no='5120883613466173618',order_date=date(2026,6,18),platform='淘宝',shop='畔色木作',status='signed',paid_amount=Decimal('100'),refund_amount=Decimal('0'),shop_received_amount=Decimal('97.40'),tracking_no='REAL')
    db.add(o); db.flush()
    o.platform_field_state={'historical_audit_v1':{'evidence_sha256':'test-evidence', 'guard':core.audit_guard(o),
        'reviewed':[{'field':'shop_received_amount','official':'100.00'},{'field':'child:1234567890123','official':'signed'}]}}
    return o


def test_review_does_not_accept_changed_business_facts(db_session):
    o=seed(db_session)
    assert core.reviewed_difference(o,'shop_received_amount','100.00')
    assert not core.reviewed_difference(o,'shop_received_amount','101.00')
    o.refund_amount=Decimal('20')
    assert not core.reviewed_difference(o,'shop_received_amount','100.00')


def test_missing_evidence_cannot_silence_a_difference(db_session):
    o=seed(db_session);o.platform_field_state['historical_audit_v1'].pop('evidence_sha256')
    assert not core.reviewed_difference(o,'shop_received_amount','100.00')


def test_money_basis_review_keeps_net_and_reports_reviewed(db_session):
    o=seed(db_session)
    row={'order_no':o.order_no,'order_date':'2026-06-18','status':'signed','shop_received_amount':'100.00','customer_confirmed_date':None,'tracking_no':None,'carrier':None}
    p={'rows':[row],'observed_at':'2026-12-03T00:00:00+08:00','shop_names':['畔色木作'],'source_sha256':'source'}
    result=core.reconcile_in_session(db_session,p)
    assert not result['held'] and not result['ops'] and len(result['reviewed'])==1
    assert o.shop_received_amount==Decimal('97.40')


def test_archived_child_never_creates_production_row_or_hides_new_status(db_session):
    o=seed(db_session)
    p={'shop_names':['畔色木作'],'observed_at':'2026-12-03T00:00:00+08:00','source_sha256':'source'}
    row={'order_no':o.order_no,'order_date':'2026-06-18','sub_order_no':'1234567890123','status':'signed'}
    r=daily.reconcile_items(db_session,p,[row])
    assert len(r['reviewed'])==1 and not r['held']
    assert db_session.query(OrderDetail).count()==0
    row['status']='cancelled'
    assert len(daily.reconcile_items(db_session,p,[row])['held'])==1


def test_actual_child_still_reconciles_normally(db_session):
    o=seed(db_session)
    line=OrderDetail(order_no=o.order_no,sub_order_no='1234567890123',source='import',line_status='paid',qty=3)
    db_session.add(line);db_session.flush()
    p={'shop_names':['畔色木作'],'observed_at':'2026-12-03T00:00:00+08:00','source_sha256':'source'}
    row={'order_no':o.order_no,'order_date':'2026-06-18','sub_order_no':'1234567890123','status':'signed'}
    assert daily.reconcile_items(db_session,p,[row])['changed']==1
    assert line.line_status=='signed' and line.qty==3
