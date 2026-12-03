from datetime import date, datetime, timezone
from decimal import Decimal as D
from types import SimpleNamespace
import pytest
from sqlalchemy import select
from app.models.temporary_campaign import TemporaryCampaignVersion as Version
from app.models.settlement import OrderSettlement
from app.services import temporary_campaign_service as s, dated_coupon_cost as f, order_financials as financials


CONFIG = {'series':'dec-super','name':'超级立减','tier':'mid','start_at':'2026-12-03T00:00:00+08:00',
          'end_at':'2026-12-04T20:00:00+08:00','activation':'after_success','divisor':'0.90',
          'official_rate':'0.10','official_rounding':'floor_cent','window_source':'已确认活动记录',
          'official_rule_source':'官方立减结果'}
SOURCE = {'item_id':'123','sku_id':'456','sku_code':'TEST01','original_target':'6000.00','custom':False}
COEF = {'handling_rate':D('.006'),'activity_rate':D('.02'),'activity_since':date(2026,5,1),'activity_until':date(2027,12,31)}
WINDOW = {'name':'12月全额承担','start_date':'2026-12-01','end_date':'2026-12-31','mode':'full','estimate_rate':'.10'}


def order(**kwargs):
    values = dict(order_no='100001', order_date=date(2026,12,3), paid_amount=D('1000'),
                  shop_received_amount=D('400'), refund_amount=D('0'), platform_fee=None, platform_field_state={})
    return SimpleNamespace(**(values | kwargs))


def context(evidence=None):
    return {'version_id':'policy1','windows':[WINDOW], 'evidence':{'100001':evidence or {}}}


def test_division_not_ten_percent_and_signup_unchanged():
    source, evidence = dict(SOURCE), {'signup_price':'10000.00'}
    row=s.calculate_row(source,evidence,CONFIG)
    assert row['target_price']=='6666.67'
    assert row['increase']=='666.67'
    assert row['new_single_discount']=='2333.33'
    assert row['actual_signup_price']=='10000.00'
    assert source==SOURCE and evidence=={'signup_price':'10000.00'}


def test_official_actual_yuan_rounding_is_distinct_from_target_cent_rounding():
    r=s.calculate_row(SOURCE,{'signup_price':'15412.50','official_discount':'1542'}, CONFIG|{'official_rounding':'ceil_yuan'})
    assert r['official_discount']=='1542'
    assert r['target_price']=='6666.67'
    assert r['new_single_discount']=='7203.83'


@pytest.mark.parametrize('rate,rounding,expected',[('.12','floor_cent','1.20'),('.12','half_up_cent','1.21'),('.12','ceil_cent','1.21')])
def test_official_rounding_is_per_campaign(rate,rounding,expected):
    row=s.calculate_row(SOURCE,{'signup_price':'10.05'},CONFIG|{'official_rate':rate,'official_rounding':rounding})
    assert row['official_discount']==expected
    assert row['status']=='blocked' and '优惠空间不足' in row['issues']


@pytest.mark.parametrize('change,reason',[({'sku_code':None},'缺精确商家编码'),({'listing_issue':'规格已下架'},'规格已下架')])
def test_identity_and_listing_blocks_stay_visible(change,reason):
    row=s.calculate_row(SOURCE|change,{'signup_price':'10000'},CONFIG)
    assert row['status']=='blocked' and reason in row['issues']


def test_unknown_actual_signup_is_not_filled_from_erp_daily():
    row=s.calculate_row(SOURCE|{'daily_price':'10000'},None,CONFIG)
    assert row['actual_signup_price'] is None and row['status']=='blocked'


def test_platform_limit_and_official_evidence_conflict():
    row=s.calculate_row(SOURCE,{'signup_price':'10000','official_discount':'999','max_final_price':'6000'},CONFIG)
    assert '超过平台到手价上限' in row['issues']
    assert '官方立减金额与本场取整规则不符' in row['issues']


def test_custom_is_independent_not_divided():
    row=s.calculate_row(SOURCE|{'custom':True,'custom_floor':'100'}, {'signup_price':'500','current_single_discount':'0'}, CONFIG)
    assert row['target_price']=='450.00' and row['increase']=='0.00' and row['new_single_discount']=='0.00'
    assert row['status']=='calculated'
    bad=s.calculate_row(SOURCE|{'custom':True,'custom_floor':'451'}, {'signup_price':'500','current_single_discount':'0'}, CONFIG)
    assert bad['status']=='blocked'


def test_versions_are_append_only_and_stale_edits_rejected(db_session):
    first=s.append(db_session,'pricing','same',{'rows':[{'price':'6000'}]},'test')
    second=s.append(db_session,'pricing','same',{'rows':[{'price':'6666.67'}]},'test',first.id)
    assert second.revision==2 and first.payload['rows'][0]['price']=='6000'
    with pytest.raises(ValueError):
        s.append(db_session,'pricing','same',{'rows':[]},'test',first.id)
    assert len(db_session.execute(select(Version)).scalars().all())==2


def test_unknown_not_effective_success_starts_at_real_time_and_expires(db_session,monkeypatch):
    # Freeze current clock only through old dates so receipt validation is real.
    config=CONFIG|{'start_at':'2026-01-03T00:00:00+08:00','end_at':'2026-01-04T20:00:00+08:00'}
    row=s.calculate_row(SOURCE,{'signup_price':'10000'},config)
    v=s.append(db_session,'pricing','receipt',{'config':config,'rows':[row]},'test')
    data={'item_id':'123','sku_id':'456','request_id':'original1','status':'unknown','evidence_ref':'receipt-unknown'}
    unknown=s.record_execution(db_session,v.id,data,'test')
    assert s.effective_target(v,unknown,'2026-01-03T13:00:00+08:00',D('6000'))==D('6000')
    success=data|{'request_id':'official-success','status':'success','modified_at':'2026-01-03T12:00:00+08:00',
                  'signup_price':'10000','single_discount':row['new_single_discount']}
    event=s.record_execution(db_session,v.id,success,'test')
    assert s.record_execution(db_session,v.id,success,'test').id==event.id
    assert s.effective_target(v,event,'2026-01-03T11:59:59+08:00',D('6000'))==D('6000')
    assert s.effective_target(v,event,'2026-01-03T12:00:00+08:00',D('6000'))==D('6666.67')
    assert s.effective_target(v,event,'2026-01-04T20:00:00+08:00',D('6000'))==D('6000')
    # Querying the historical order after expiry still returns its historic basis.
    assert s.effective_target(v,event,'2026-01-04T19:59:59+08:00',D('6000'))==D('6666.67')


def test_actual_coupon_over_eight_percent_is_not_discarded():
    o=order();e={'has_coupon':True,'coupon':D('150'),'has_basic':True,'basic':D('6'),'receipts':D('1000')}
    result=f.breakdown(o,COEF,context(e))
    assert result['total']==D('156') and result['actual']==D('156') and result['reserve']==0
    assert financials.platform_deduction(o,COEF|{'dated_coupon_context':context(e)})==D('156')


def test_unpaid_balance_is_not_a_platform_fee():
    result=f.breakdown(order(),COEF,context({'receipts':D('400')}))
    assert result['unreceived']==D('600') and result['total']==D('106')
    assert result['actual']==0 and result['reserve']==D('106')


def test_partial_evidence_keeps_reserve_then_complete_replaces_it():
    e={'has_coupon':True,'coupon':D('80'),'has_basic':True,'basic':D('6'),'receipts':D('1000')}
    assert f.breakdown(order(),COEF,context(e))['total']==D('106')
    e['fingerprint']='f1'
    ctx=context(e)|{'coverage':{'100001':{'complete':True,'evidence_ref':'bill-manifest','fingerprint':'f1'}}}
    result=f.breakdown(order(),COEF,ctx)
    assert result['total']==D('86') and result['reserve']==0


def test_confirmed_total_is_not_added_again():
    o=order(platform_fee=D('135'),platform_field_state={'platform_fee_basis':'confirmed_amount'})
    result=f.breakdown(o,COEF,context({'has_coupon':True,'coupon':D('150')}))
    assert result['total']==D('135')


def test_missing_bill_retains_estimate_not_zero():
    result=f.breakdown(order(),COEF,context())
    assert result['total']==D('106') and result['reserve']==D('106')


def test_unknown_expense_keeps_a_cost_reserve_not_zero():
    result=f.breakdown(order(),COEF,context({'unknown_expense':D('200')}))
    assert result['total']==D('200') and result['actual']==0


def test_cross_month_refund_stays_with_december_order_and_no_duplicate_sources(db_session):
    rows=[OrderSettlement(source='alipay',pay_no='coupon1',order_no='100001',settle_time=datetime(2026,12,30),
                          expense=D('150'),income=0,description='消费券代付扣回'),
          OrderSettlement(source='alipay',pay_no='return1',order_no='100001',settle_time=datetime(2027,1,5),
                          expense=0,income=D('150'),description='消费券代付扣回退回'),
          OrderSettlement(source='wechat',pay_no='mirror',order_no='100001',expense=D('150'),income=0,description='消费券代付扣回')]
    db_session.add_all(rows);db_session.flush()
    evidence=f.load_evidence(db_session)
    assert evidence['100001']['coupon']==0 and len(evidence['100001']['pay_nos'])==2
    result=f.breakdown(order(refund_amount=D('1000')),COEF,context(evidence['100001']))
    assert result['total']==0
    assert f.window_for(order(),context())['mode']=='full'
    assert f.window_for(order(order_date=date(2027,1,1)),context()) is None


def test_january_and_historical_orders_keep_the_original_calculation():
    for day in (date(2026,11,30),date(2027,1,1)):
        o=order(order_date=day)
        assert financials.platform_deduction(o,COEF|{'dated_coupon_context':context()})==financials.platform_deduction(o,COEF)==D('26')


def test_overlapping_windows_and_invalid_rate_rejected():
    with pytest.raises(ValueError): f.validate_windows([WINDOW,WINDOW|{'name':'overlap'}])
    with pytest.raises(ValueError): f.validate_windows([WINDOW|{'estimate_rate':'1.1'}])


def test_policy_revision_preserves_prior_windows(db_session):
    one=s.save_policy(db_session,[WINDOW],'test')
    two=s.save_policy(db_session,[WINDOW|{'estimate_rate':'.12'}],'test',one.id)
    assert one.payload['windows'][0]['estimate_rate']=='.10'
    assert two.revision==2


def test_coverage_is_bound_to_actual_bill_revision(db_session):
    from app.models.order import Order
    db_session.add(Order(platform='淘宝',order_no='100001', order_date=date(2026,12,3), paid_amount=D('1000')))
    bill=OrderSettlement(source='agent',pay_no='fee1',order_no='100001',income=0,expense=D('80'),description='消费券扣回')
    db_session.add(bill);db_session.flush()
    s.save_policy(db_session,[WINDOW],'test')
    v=s.confirm_fee_coverage(db_session,'100001','完整账单核对','test')
    ctx=f.load_context(db_session)
    assert f.breakdown(order(),COEF,ctx)['total']==D('80')
    bill.expense=D('90');db_session.flush()
    result=f.breakdown(order(),COEF,f.load_context(db_session))
    assert result['total']==D('106') and '核齐后账单有变化，需重新确认' in result['issues']
    assert v.payload['fingerprint']!=f.load_evidence(db_session)['100001']['fingerprint']


def test_real_dated_discount_consumer_expires_and_reads_current_erp(db_session):
    from app.models.pricing_ext import PricingSkuPromo
    config=CONFIG|{'start_at':'2026-01-03T00:00:00+08:00','end_at':'2026-01-04T20:00:00+08:00'}
    row=s.calculate_row(SOURCE,{'signup_price':'10000'},config)
    v=s.append(db_session,'pricing','consume',{'config':config,'rows':[row]},'test')
    from app.models.pricing import PricingSku
    db_session.add(PricingSku(product_code='T',sku='规格',sku_code='TEST01',daily_price=D('10000')))
    db_session.add(PricingSkuPromo(sku_code='TEST01',mid_buyer_price=D('6100')));db_session.flush()
    s.record_execution(db_session,v.id,{'item_id':'123','sku_id':'456','request_id':'real1','status':'success',
        'evidence_ref':'official','modified_at':'2026-01-03T12:00:00+08:00','signup_price':'10000','single_discount':row['new_single_discount']},'test')
    live=s.discount_at(db_session,v.id,'123','456','2026-01-03T12:00:00+08:00')
    expired=s.discount_at(db_session,v.id,'123','456','2026-01-04T20:00:00+08:00')
    assert live['target_price']=='6666.67' and live['basis']=='temporary_executed'
    assert expired['target_price']=='6100.00' and expired['single_discount']=='2900.00'


def test_low_price_official_exact_cents_and_full_merchant_component():
    r=s.calculate_row(SOURCE|{'original_target':'20'}, {'signup_price':'25'},CONFIG|{'official_rounding':'ceil_yuan'})
    assert r['official_discount']=='2.50'
    e={'has_coupon':True,'coupon':D('100'),'has_merchant_coupon':True,'merchant_coupon':D('20')}
    assert f.breakdown(order(),COEF,context(e))['coupon']==D('120')

def test_real_app_mount_and_permission_boundaries(db_session):
    from fastapi.testclient import TestClient
    from app.main import app
    from app.database import get_db
    from app.dependencies import get_current_user
    from sqlalchemy.orm import Session
    connection=db_session.bind.connect()
    api_session=Session(bind=connection)
    user=SimpleNamespace(id=1,username='local-audit',role='admin',is_active=True,page_permissions=['pricing'])
    app.dependency_overrides[get_db]=lambda:api_session
    app.dependency_overrides[get_current_user]=lambda:user
    try:
        client=TestClient(app)
        path='/api/campaigns/temporary'
        response=client.post(path+'/coupon-policy',json={'windows':[WINDOW]})
        assert response.status_code==200, response.text
        previous=response.json()['id']
        assert client.get(path+'/coupon-policy').json()['policy']['id']==previous
        conflict=client.post(path+'/coupon-policy',json={'windows':[WINDOW]})
        assert conflict.status_code==422
        user.role='viewer'
        assert client.get(path+'/versions').status_code==200
        assert client.post(path+'/recalculate-fees',json={}).status_code==403
        assert client.get(path+'/coupon-policy').status_code==403
    finally:
        app.dependency_overrides.clear()
        api_session.close();connection.close()


def test_partial_and_full_refunds_keep_unreturned_real_fees():
    e={'has_coupon':True,'coupon':D('100'),'has_basic':True,'basic':D('6')}
    assert f.breakdown(order(refund_amount=D('500')),COEF,context(e))['total']==D('106')
    assert f.breakdown(order(refund_amount=D('1000')),COEF,context(e))['total']==D('106')
    e['coupon']=D('50');e['basic']=D('3')
    assert f.breakdown(order(refund_amount=D('500')),COEF,context(e))['total']==D('53')
    assert f.window_for(order(platform='小红书'),context()) is None


def test_additive_migration_keeps_existing_business_table():
    import importlib.util
    from pathlib import Path
    from sqlalchemy import create_engine, text, inspect
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    path=Path(__file__).parents[1]/'alembic/versions/0162_temporary_campaign.py'
    spec=importlib.util.spec_from_file_location('temporary_migration',path)
    migration=importlib.util.module_from_spec(spec);spec.loader.exec_module(migration)
    engine=create_engine('sqlite:///:memory:')
    with engine.begin() as conn:
        conn.execute(text('create table original_prices (amount integer)'))
        conn.execute(text('insert into original_prices values (6000)'))
        with Operations.context(MigrationContext.configure(conn)):
            migration.upgrade()
        assert conn.execute(text('select amount from original_prices')).scalar()==6000
        assert {'temporary_campaign_versions','temporary_campaign_executions'} <= set(inspect(conn).get_table_names())
