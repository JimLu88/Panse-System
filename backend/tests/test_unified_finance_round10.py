"""Round ten: re-read the actual control columns, don't let them become a second ledger."""
from types import SimpleNamespace
from copy import deepcopy
import pytest

from app.services import unified_finance_cost_policy as policy
from app.services import unified_finance_order_rules as rules
from app.services.unified_finance_runtime import parameter_change
from tests.test_unified_finance_api import workspace
from tests.test_unified_finance_cost_policy import inputs
from tests import test_unified_finance_drilldown as drill
from tests import test_unified_finance_order_rules as t


def control_case():
    definitions, records, manifest = inputs()
    records[0].update(核定金额=4,月结覆盖预估=2,月结实账=1.5,本批计入成本=3.5,本批利润变化=1.5,当前开关试算利润变化=1.5)
    manifest=policy.digest(policy.canonical_records(records))
    config={'income_table_id':'income','cost_controls':{'rules':'rules','items':'items',
        'manifest':manifest,'coverage_manifest':policy.coverage_digest(records)}}
    tables={'income':[{'小红书收入计入利润':'暂不计入','小红书生效日':'2026-01-01','小红书截止日':'2026-12-31'}],
        'items':records,'rules':definitions+policy.fee_rows({})}
    class Client:
        state={'bases':{'calculation':{'app_token':'local'}}}
        def page_all(self,path):
            return [{'fields':x} for x in tables[path.split('/')[-2]]]
    return Client(),config,tables


@pytest.mark.parametrize('field',['月结覆盖预估','月结实账','本批计入成本','本批利润变化','原金额','核定金额'])
def test_reject_stale_monthly_and_formula_columns(field):
    client,config,tables=control_case()
    policy.read_parameters(client,config)
    tables['items'][0][field]+=0.01
    with pytest.raises(ValueError):
        policy.read_parameters(client,config)


@pytest.mark.parametrize('field,value',[('平台手续费率（%）','-2'),('税率（%）','0.00001'),
    ('常规消费券预估率（%）','100'),('常规消费券截止日','2020-01-01'),('定制成本兜底','2')])
def test_refuse_invalid_rate_config(field,value):
    rows=policy.fee_rows({})
    next(r for r in rows if r['规则']==field)['设置']=value
    with pytest.raises(ValueError):
        policy.parse_fees(rows)


@pytest.mark.parametrize('kind',['income','fee','switch'])
def test_parameter_poll_matches_last_batch_not_last_poll(kind):
    client,config,tables=control_case()
    current=policy.read_parameters(client,config)
    last=SimpleNamespace(payload={'parameter_hash':policy.digest(current)})
    assert not parameter_change(client,config,last)
    if kind=='income':tables['income'][0]['小红书收入计入利润']='计入'
    if kind=='switch':
        next(x for x in tables['rules'] if x['规则']=='配件核定值')['设置']='暂停'
        with pytest.raises(ValueError):
            parameter_change(client,config,last)
        tables['items'][0]['当前开关试算利润变化']=0
    if kind=='fee':next(r for r in tables['rules'] if r['规则']=='税率（%）')['设置']='1'
    assert parameter_change(client,config,last)
    assert parameter_change(client,config,last)


def test_fee_inputs_affect_only_targeted_operands():
    client,config,tables=control_case()
    next(r for r in tables['rules'] if r['规则']=='税率（%）')['设置']='3.25'
    cfg=policy.read_parameters(client,config)
    cfg.pop(policy.KEY)
    raw=t._base_raw([t._order("1001")])
    snap=t.build_snapshot(source=raw,income_settings=cfg)
    c={r['category']:r for r in snap['normalized']['components'] if r.get('order_id')=='1001'}
    assert c['tax']['estimate_cents']==16250
    assert c['platform']['estimate_cents']==13000


@pytest.mark.parametrize('price,expected',[('0',0),('130',13000),('1400',None),(None,None)])
def test_board_only_exact_sku_and_record(price,expected):
    code='PPS2633010022597'
    rows={code:[{'bed_board':price}]}
    assert rules.bed_slat_component_cents(code,80000,rows)==expected
    assert rules.bed_slat_component_cents(code,80000,{}) is None
    rows[code]*=2
    assert rules.bed_slat_component_cents(code,80000,rows) is None


def test_order_number_suffix_is_not_transfer_evidence():
    small,other='5111960006238027720','4502232975001027720'
    x=t._order(small,remark='追加补差价',paid_amount='686')
    orders={small:x,other:t._order(other,paid_amount='3072')}
    assert rules.detect_primary_order_transfer(x,small,orders) is None
    x['remark']='用户确认：定制补差价主订单：'+other+'；全部成本已计入主单'
    assert rules.detect_primary_order_transfer(x,small,orders)==other


def test_fixed_metric_drills_salary_rent_and_preserves_old_batch(workspace):
    data=drill.fixture_data()
    for row in data['historical_months']:
        row.update(fixed_scope='all_fixed_v1',fixed_cost_cents=row['rent_cents'])
    for row in data['components']:
        if row['id']=='software':
            row.update(fixed_source_id='salary:1',category='人工费用')
            data['historical_months'][1]['fixed_cost_cents']+=row['cost_cents']
    bid=drill.seed(workspace,datasets=data)
    resp=drill.request(workspace,bid,'fixed_cost_cents')
    assert resp.status_code==200
    assert resp.json()['detail_total_cents']==resp.json()['expected_cents']==1600
    assert drill.request(workspace,bid,'rent_cents').json()['detail_total_cents']==1200
    old=drill.seed(workspace,version='old')
    assert drill.request(workspace,old,'fixed_cost_cents').status_code==409
