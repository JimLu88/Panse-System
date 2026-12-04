from copy import deepcopy
from hashlib import md5

import pytest

from app.services.unified_finance_source import build_snapshot
from app.services.unified_finance_engine import calculate

def source(**tables):
    return {'observed_at':'2026-07-31T12:00:00+08:00','tables':tables,'settings':[]}


def order(**kwargs):
    return {'id':1,'order_date':'2026-06-02','status':'signed','paid_amount':'1000',
        'refund_amount':'0','qty':1,'wood_cost_est':'200','est_parts':'20',
        'est_packing':'50','est_logistics':'100','est_install':'80',**kwargs}


def flow(**kwargs):
    return {'id':1,'transaction_time':'2026-07-02T10:00:00+08:00',**kwargs}


def fee_source():
    oid = '3314968645027025468'
    reason = f'补拍专链 基础软件服务费({oid})扣款'
    f = flow(account='企业号', transaction_no='2026072923001125431453053356',
        transaction_type='其它', amount='-25.28', balance='99.00',
        reconciliation_type='platform_fee', platform_order_no=oid,
        related_order_no='T200P'+oid, remark=reason)
    identity = ':'.join(str(f[k]) for k in ('account','transaction_no','transaction_type','amount','balance'))
    bill = {'id':7, 'pay_no':'ali:'+md5(identity.encode()).hexdigest(),
        'order_no':oid, 'income':'0.00', 'expense':'25.28',
        'settle_time':f['transaction_time'], 'description':'软件服务费-基础', 'remark':reason}
    after = {'id':8,'platform_order_no':oid,'status':'auto','direct_compensation':'25.28',
        'alipay_flow_no':f['transaction_no'],'reason':reason,'payment_link_managed':False}
    return source(orders=[order(order_no=oid)], alipay_flows=[f], order_settlements=[bill], after_sales=[after])


def test_exact_fee_mirror_is_visible_zero_and_original_cash_unchanged():
    raw=fee_source(); original=deepcopy(raw)
    snap=build_snapshot(source=raw); result=calculate(snap)
    row=next(c for c in snap['normalized']['components'] if c['id']=='aftersales:8:direct_compensation')
    assert row['estimate_cents']==0
    assert row['source_basis']['original_amount_cents']==2528
    assert row['actuals'][0]['evidence']['source_ids']==['after_sales:8','alipay_flows:1','order_settlements:7']
    assert next(c for c in result['datasets']['components'] if c['id']==row['id'])['cost_cents']==0
    assert next(c for c in result['datasets']['components'] if c['category']=='platform')['actual_cents']==2528
    assert snap['normalized']['cash_events'][0]['amount_cents']==-2528
    assert raw==original
    assert any(p['id']=='platform_fee_mirror' for p in result['datasets']['calculation_policies'])


@pytest.mark.parametrize('change',[
    'manual','managed','payment_link','amount','order','reason','missing_settlement',
    'wrong_import_identity','wrong_time','wrong_settlement_amount','duplicate_flow',
    'duplicate_settlement','not_platform_fee','unconsumed_fee','future_settlement',
])
def test_uncertain_or_manual_record_is_not_erased(change):
    raw=fee_source(); t=raw['tables']; a=t['after_sales'][0]; s=t['order_settlements'][0]; f=t['alipay_flows'][0]
    if change=='manual': a['status']='processed'
    elif change=='managed': a['payment_link_managed']=True
    elif change=='payment_link': t['after_sales_payment_links']=[{'id':99,'after_sales_id':8,'status':'cancelled'}]
    elif change=='amount': a['direct_compensation']='25.27'
    elif change=='order': f['platform_order_no']='OTHER'
    elif change=='reason': a['reason']='客户补偿'
    elif change=='missing_settlement': t['order_settlements']=[]
    elif change=='wrong_import_identity': s['pay_no']='different'
    elif change=='wrong_time': s['settle_time']='2026-07-03T10:00:00+08:00'
    elif change=='wrong_settlement_amount': s['expense']='25.27'
    elif change=='duplicate_flow': t['alipay_flows'].append({**f,'id':2})
    elif change=='duplicate_settlement': t['order_settlements'].append({**s,'id':9})
    elif change=='not_platform_fee': f['reconciliation_type']='aftersales'
    elif change=='unconsumed_fee': s.update(description='其他扣款',remark='其他扣款')
    elif change=='future_settlement': s['settle_time']='2027-01-01T10:00:00+08:00'
    snap=build_snapshot(source=raw)
    row=next(c for c in snap['normalized']['components'] if c['id']=='aftersales:8:direct_compensation')
    assert row['estimate_cents'] in (2527,2528)
    assert not row['source_basis'].get('deduplication_confirmed')


def test_other_service_cost_on_same_aftersales_is_preserved_and_proof_reversible():
    raw=fee_source(); raw['tables']['after_sales'][0]['second_visit_fee']='80'
    first=build_snapshot(source=raw)
    rows={c['id']:c for c in first['normalized']['components']}
    assert rows['aftersales:8:second_visit_fee']['estimate_cents']==8000
    assert rows['aftersales:8:direct_compensation']['estimate_cents']==0
    raw['tables']['order_settlements']=[]
    second=build_snapshot(source=raw)
    assert next(c for c in second['normalized']['components'] if c['id']=='aftersales:8:direct_compensation')['estimate_cents']==2528


def test_same_transaction_number_payment_fee_and_refund_are_distinct_cash_facts():
    raw=fee_source(); f=raw['tables']['alipay_flows'][0]
    raw['tables']['alipay_flows'] += [
        {**f,'id':2,'transaction_type':'交易付款','amount':'1000','remark':'收款','reconciliation_type':'customer_payment'},
        {**f,'id':3,'transaction_type':'交易退款','amount':'-10','remark':'退款','reconciliation_type':'refund'},
    ]
    snapshot=build_snapshot(source=raw)
    assert len(snapshot['normalized']['cash_events'])==3
    assert next(c for c in snapshot['normalized']['components'] if c['id']=='aftersales:8:direct_compensation')['estimate_cents']==0
