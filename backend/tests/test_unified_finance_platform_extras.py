from copy import deepcopy
from hashlib import md5

import pytest

from app.services.unified_finance_source import build_snapshot
from app.services.unified_finance_engine import calculate
from tests.test_unified_finance_source import order, flow, make_source


OID = '1234567890123456'


def source():
    return make_source(orders=[order(order_no=OID)], alipay_flows=[flow(account='企业号',
        reconciliation_type='platform_fee', amount='-0.26',
        transaction_time='2026-07-01T10:00:00',
        remark='消费者体验提升计划服务费_订单号'+OID)])


def extras(snap):
    return [c for c in snap['normalized']['components'] if c['id'].startswith('platform-extra:')]


def test_extra_service_separate_from_coupon_and_paid_only_once_original_month():
    raw=source(); saved=deepcopy(raw)
    snap=build_snapshot(source=raw); result=calculate(snap)
    assert raw==saved
    c=extras(snap)[0]
    assert c['month']=='2026-05' and c['order_id']==OID
    assert c['actuals'][0]['amount_cents']==26 and c['actuals'][0]['final']
    base=next(c for c in snap['normalized']['components'] if c['id']==f'order:{OID}:platform')
    assert base['estimate_cents']==2600 and base['actuals']==[]
    audit=next(r for r in result['datasets']['cash_treatment'] if r['id']=='alipay:1')
    assert audit['allocated_cents']==26 and audit['pending_cents']==0 and audit['excess_cents']==0
    assert snap==build_snapshot(source=snap)


@pytest.mark.parametrize('change', [
    {'account':'主力号'}, {'platform_order_no':'2234567890123456'},
    {'remark':'消费者体验提升计划服务费_订单号'+OID+'?'}, {'reconciliation_type':'refund'},
    {'amount':'0.26'},
])
def test_ambiguous_identity_or_direction_does_not_add_fee(change):
    raw=source();raw['tables']['alipay_flows'][0].update(change)
    assert not extras(build_snapshot(source=raw))


def test_confirmed_aggregate_never_assumed_to_exclude_extra_fee():
    raw=source();raw['tables']['orders'][0].update(platform_fee='26.26',platform_field_state={'platform_fee_basis':'confirmed_amount'})
    snap=build_snapshot(source=raw)
    assert not extras(snap)
    assert any(g['code']=='platform_extra_coverage_review' for g in snap['normalized']['gaps'])


@pytest.mark.parametrize('table',['after_sales','daily_operations'])
def test_existing_other_fee_reference_not_counted_twice(table):
    raw=source();raw['tables'][table]=[{'id':2,'alipay_flow_no':'T1'}]
    assert not extras(build_snapshot(source=raw))


def test_existing_original_statement_mirror_not_counted_twice():
    raw=source();f=raw['tables']['alipay_flows'][0]
    key=':'.join(str(f.get(k)) for k in ('account','transaction_no','transaction_type','amount','balance'))
    raw['tables']['order_settlements']=[{'id':1,'pay_no':'ali:'+md5(key.encode()).hexdigest()}]
    assert not extras(build_snapshot(source=raw))


def test_refund_requires_precise_original_fee_pairing():
    raw=source();raw['tables']['alipay_flows'].append(dict(raw['tables']['alipay_flows'][0],id=2,amount='0.26'))
    snap=build_snapshot(source=raw)
    assert len(extras(snap))==1 and extras(snap)[0]['estimate_cents']==26 and not extras(snap)[0]['actuals']
    assert any(g['code']=='platform_extra_refund_pairing_review' and g['reserve_cents']==26 for g in snap['normalized']['gaps'])


def test_duplicate_order_or_original_identity_not_auto_assigned():
    raw=source();raw['tables']['orders'].append(dict(raw['tables']['orders'][0],id=2))
    assert not extras(build_snapshot(source=raw))


def test_official_withholding_wrapper_uses_exact_purpose_not_payer_identity():
    raw=source();raw['tables']['alipay_flows'][0]['remark']='代扣款（扣款用途：消费者体验提升计划服务费_订单号'+OID+'，付款方：测试企业(个体工商户)，Email：redacted）'
    snap=build_snapshot(source=raw)
    assert len(extras(snap))==1 and extras(snap)[0]['order_id']==OID


def test_individual_business_account_explicit_platform_fee_also_included():
    raw=source();raw['tables']['alipay_flows'][0]['account']='个体户私账'
    assert len(extras(build_snapshot(source=raw)))==1


@pytest.mark.parametrize('change',[{'status':'cancelled'},{'is_refill':True},{'status':'closed'}])
def test_excluded_sale_does_not_erase_genuine_separate_service_charge(change):
    raw=source();raw['tables']['orders'][0].update(change)
    snap=build_snapshot(source=raw);result=calculate(snap)
    assert not snap['normalized']['orders']
    c=extras(snap)[0]
    assert c['order_id'] is None and c['source_basis']['original_order_id']==OID
    computed=next(r for r in result['datasets']['components'] if r['id']==c['id'])
    assert computed['cost_cents']==26 and computed['paid_cents']==26
    assert not any(e['code']=='invalid_component' for e in result['datasets']['exceptions'])


def test_missing_order_keeps_actual_debit_as_visible_provisional_cost_not_zero():
    raw=source();raw['tables']['orders']=[]
    snap=build_snapshot(source=raw);result=calculate(snap)
    c=extras(snap)[0]
    assert c['month']=='2026-07' and c['estimate_cents']==26 and not c['actuals']
    assert not snap['normalized']['orders'] and c['source_basis']['expense_month_provisional']
    assert next(r for r in result['datasets']['components'] if r['id']==c['id'])['cost_cents']==26
    assert any(g['code']=='platform_extra_order_month_missing' and g['reserve_cents']==26 for g in snap['normalized']['gaps'])


def confirmed_source(total):
    raw=source();raw['tables']['orders'][0].update(platform_fee=total,platform_field_state={'platform_fee_basis':'confirmed_amount'})
    raw['tables']['order_settlements']=[
        {'id':1,'order_no':OID,'pay_no':'BASE','settle_time':'2026-07-01T10:00:00',
         'income':'0','expense':'0.13','description':'基础软件服务费'},
        {'id':2,'order_no':OID,'pay_no':'IN','settle_time':'2026-07-01T10:00:01',
         'income':'1000','expense':'0','description':'交易收入'}]
    return raw


def test_confirmed_whole_fee_exactly_closes_base_and_extra_payment_no_second_cost():
    snap=build_snapshot(source=confirmed_source('0.39'));result=calculate(snap)
    assert not extras(snap)
    base=next(r for r in result['datasets']['components'] if r['id']==f'order:{OID}:platform')
    assert base['cost_cents']==39 and base['paid_cents']==39
    audit=next(r for r in result['datasets']['cash_treatment'] if r['id']=='alipay:1')
    assert audit['allocated_cents']==26 and audit['excess_cents']==0 and audit['pending_cents']==0


def test_disproved_zero_confirmation_does_not_hide_different_actual_extra_fee():
    snap=build_snapshot(source=confirmed_source('0'));result=calculate(snap)
    assert len(extras(snap))==1 and extras(snap)[0]['actuals'][0]['amount_cents']==26
    assert not any(e['code']=='invalid_allocation' for e in result['datasets']['exceptions'])


def test_unclosed_confirmed_aggregate_not_guessed_by_nearby_amount():
    snap=build_snapshot(source=confirmed_source('0.40'))
    assert not extras(snap) and not snap['normalized']['allocations']
    assert any(g['code']=='platform_extra_coverage_review' for g in snap['normalized']['gaps'])
