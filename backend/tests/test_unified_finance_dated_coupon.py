from app.services.unified_finance_source import build_snapshot
from app.services.unified_finance_engine import calculate
from tests.test_unified_finance_source import make_source, order


def policy():
    return {'id':'dec-policy','revision':1,'kind':'coupon_policy','payload':{'windows':[
        {'start_date':'2026-12-01','end_date':'2026-12-31','mode':'full','estimate_rate':'0.10'},
        {'start_date':'2027-01-01','end_date':'2027-12-31','mode':'normal','estimate_rate':'0.02'}]}}


def settle(id, expense, description, *, income='0', day='2027-01-03', oid='O1'):
    return {'id':id,'pay_no':str(id),'order_no':oid,'source':'alipay','settle_time':day,
            'income':income,'expense':expense,'description':description,'entry_type':'其它'}


def test_december_full_coupon_late_settlement_and_return_count_once():
    raw=make_source(orders=[order(order_date='2026-12-03',platform_fee='26')],
        temporary_campaign_versions=[policy()],order_settlements=[
            settle(1,'0','货款收款',income='1000'),settle(2,'120','消费券扣回'),
            settle(3,'0','消费券返还',income='10'),settle(4,'6','软件服务费')])
    snap=build_snapshot(source=raw,as_of='2027-01-10',year=2027)
    row=next(c for c in snap['normalized']['components'] if c['id']=='order:O1:platform')
    assert row['estimate_cents']==10600
    assert row['actuals'][0]['amount_cents']==11600
    result=calculate(snap)
    actual=next(c for c in result['datasets']['components'] if c['id']=='order:O1:platform')
    assert actual['cost_cents']==11600
    assert actual['month']=='2026-12'
    receipt=snap['normalized']['receivables'][0]
    assert receipt['received_cents']==88400 and receipt['settlement_fee_cents']==11600


def test_january_restores_normal_rate_and_does_not_expense_platform_advance():
    snap=build_snapshot(source=make_source(orders=[order(order_date='2027-01-02')],
        temporary_campaign_versions=[policy()],order_settlements=[
            settle(1,'100','消费券扣回'),settle(2,'6','软件服务费')]),as_of='2027-01-10',year=2027)
    row=next(c for c in snap['normalized']['components'] if c['id']=='order:O1:platform')
    assert row['estimate_cents']==2600 and row['actuals'][0]['amount_cents']==600


def test_refund_reduces_estimate_but_retains_real_nonreturned_fee():
    snap=build_snapshot(source=make_source(orders=[order(order_date='2026-12-02',refund_amount='1000')],
        temporary_campaign_versions=[policy()],order_settlements=[settle(1,'6','软件服务费')]),
        as_of='2027-01-10',year=2027)
    row=next(c for c in snap['normalized']['components'] if c['id']=='order:O1:platform')
    assert row['estimate_cents']==0 and row['actuals'][0]['amount_cents']==600


def test_dated_policy_is_captured_in_financial_source_version():
    raw=make_source(orders=[order(order_date='2026-12-02')],temporary_campaign_versions=[policy()])
    first=build_snapshot(source=raw,as_of='2026-12-03')
    raw['tables']['temporary_campaign_versions'][0]['payload']['windows'][0]['estimate_rate']='0.12'
    second=build_snapshot(source=raw,as_of='2026-12-03')
    assert first['financial_source_version']!=second['financial_source_version']


def test_temporary_tab_shows_price_evidence_without_creating_income():
    raw=make_source(temporary_campaign_versions=[{'id':'v1','kind':'pricing','revision':1,'series':'super',
        'payload':{'config':{'name':'超级立减','start_at':'2026-12-03T20:00:00+08:00','end_at':'2026-12-31T23:59:59+08:00'},
                   'rows':[{'sku_code':'SKU1','sku_id':'S1','item_id':'I1','original_target':'6000',
                            'target_price':'6666.67','increase':'666.67','new_single_discount':'100'}]}}],
        temporary_campaign_executions=[{'id':'e1','version_id':'v1','item_id':'I1','sku_id':'S1',
                                       'created_at':'2026-12-03T21:00:00+08:00','status':'success'}])
    snap=build_snapshot(source=raw,as_of='2026-12-03')
    row=snap['source_datasets']['source__temporary_campaign_versions']['rows'][0]
    assert row['target_price_cents']==666667 and row['increase_cents']==66667
    assert row['status']=='success'
    assert snap['normalized']['orders']==[] and snap['normalized']['components']==[]
