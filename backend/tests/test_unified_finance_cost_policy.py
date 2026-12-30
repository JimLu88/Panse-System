from copy import deepcopy
import json

import pytest

from app.services import unified_finance_cost_policy as policy
from app.services.unified_finance_order_rules import load_rule_parameters


def fixture(*cats):
    return dict(as_of='2026-12-12', tables={'orders':[{'order_no':'a'}]}, normalized={
        'orders':[dict(id='a',month='2026-06')], 'components':[
            dict(id='a:'+cat,order_id='a',category=cat,quantity=1,estimate_cents=500,
                 conservative_cents=500,actuals=[]) for cat in cats],
        'gaps':[], 'cost_policy':dict(records=[], switches={r:True for r in policy.RULES})})


def decide(s, cat='parts', rule='配件核定值', before=500, target=280):
    d=dict(order_id='a',month='2026-06',rule=rule,category=cat,before=before,target=target,
           basis='核定',proof=policy.Evidence(s).anchor('a',cat))
    s['normalized']['cost_policy']['records'].append(d)
    return d


def inputs():
    rules=policy.rule_rows(load_rule_parameters())
    items=[dict(zip(policy.ITEM_FIELDS,['a','2026-06','配件核定值','配件',5,0,'核定','b'*64]))]
    return rules,items,policy.digest(policy.canonical_records(items))


def test_parameter_table_exact_read_and_switch():
    rows,items,manifest=inputs()
    next(x for x in rows if x['规则']=='配件核定值')['设置']='暂停'
    next(x for x in rows if x['规则']=='插座单价（元）')['设置']='66.11'
    class Client:
        def page_all(self,path):
            return [{'fields':x} for x in (rows if '/r/' in path else items)]
    settings=policy.read_controls(Client(),{'app_token':'app'},dict(rules='r',items='i',manifest=manifest))
    assert load_rule_parameters(settings)['插座单价分']==6611
    assert json.loads(settings[policy.KEY])['switches']['配件核定值'] is False


@pytest.mark.parametrize('bad',['duplicate','tamper','missing','empty','fraction','category','rule','code','percent','zero'])
def test_invalid_review_is_blocked(bad):
    rows,items,manifest=inputs()
    if bad=='duplicate':items*=2
    if bad=='tamper':items[0]['核定金额']=1
    if bad=='missing':rows.pop()
    if bad=='empty':items.clear()
    if bad=='fraction':items[0]['原金额']=0.101
    if bad=='category':items[0]['费用项']='维修'
    if bad=='rule':rows.append(rows[0])
    if bad=='code':items[0]['核对码']='a'*64
    if bad=='percent':next(x for x in rows if x['规则'].endswith('百分数'))['设置']='102'
    if bad=='zero':next(x for x in rows if x['规则']=='样块除数（元）')['设置']='0'
    with pytest.raises(ValueError):
        policy.parse(rows,items,manifest)


@pytest.mark.parametrize('change',['refund','paid','order','pause','before','accepted'])
def test_stale_or_paused_never_zeros_cost(change):
    s=fixture('parts')
    n=s['normalized']
    d=decide(s,target=0)
    if change=='refund':n['refunds']=[dict(order_id='a',id='x')]
    if change=='paid':n['allocations']=[dict(component_id='a:parts',id='paid',amount_cents=1)]
    if change=='order':s['tables']['orders'][0]['remark']='新备注'
    if change=='pause':n['cost_policy']['switches'][d['rule']]=False
    if change=='before':d['before']=501
    rows=policy.apply(s)
    assert (rows[0]['status']=='已采用')==(change=='accepted')
    assert n['components'][0]['estimate_cents']==(0 if change=='accepted' else 500)
    assert bool(n['gaps'])==(change not in ('accepted','pause'))


@pytest.mark.parametrize('change',['ok','full','source','conflict','gap','small','no_proof'])
def test_supplier_amount_is_only_substituted_once(change):
    s=fixture('parts')
    comp=s['normalized']['components'][0]
    comp['quantity']=500
    for i in range(2):
        link=f'monthly:bill{i}:a'
        comp['actuals'].append(dict(id='purchase-cost:'+link,start=100*i,quantity=100,
            amount_cents=94,final=True,evidence=dict(source='verified_monthly_supplier_bill',link_key=link)))
    last=comp['actuals'][-1]
    if change=='full':last['quantity']=400
    if change=='gap':last['start']=110
    if change=='source':last['evidence']['source']='other'
    if change=='no_proof':last['evidence']={}
    if change=='conflict':last['final']=False
    original=deepcopy(comp)
    decide(s,before=488,target=199 if change=='small' else 350)
    rows=policy.apply(s)
    if change=='ok':
        assert comp['quantity']==comp['estimate_cents']==350
        assert comp['actuals']==original['actuals']
        assert rows[0]['status']=='已采用'
    else:
        assert comp==original and rows[0]['status']=='待复核'


def test_combined_install_rollback():
    s=fixture('logistics','install')
    for cat in ['logistics','install']:decide(s,cat,'打包与送装',target=0)
    s['normalized']['components'][1]['estimate_cents']=505
    before=deepcopy(s['normalized']['components'])
    assert {r['status'] for r in policy.apply(s)}=={'待复核'}
    assert before==s['normalized']['components']


def test_extra_package_only_uncovered():
    s=fixture('packing')
    n=s['normalized']
    n['components'][0]['actuals']=[dict(amount_cents=180,final=True)]
    decide(s,'packing','打包与送装',before=180,target=440)
    assert policy.apply(s)[0]['status']=='已采用'
    assert n['components'][1]['estimate_cents']==260
    assert n['components'][1]['source_basis']['review']['included_cents']==180


def test_paid_repair_once():
    s=fixture('install')
    s['tables'].update(wanshifu_orders=[dict(id=5,matched_order_no='a',wsf_order_no='P11',status='交易成功',
        service_type='家具|维修',net_amount='5')],after_sales=[dict(id=7,platform_order_no='a',
        remark='工单 P11',wanshifu_deduction='5')])
    s['installation_match_evidence']={'5':{'review':{'allow_cost_write':True}}}
    decide(s,'aftersales','维修漏列',before=0,target=500)
    assert policy.apply(s)[0]['status']=='已采用'
    assert policy.apply(s)[0]['status']=='待复核'
    assert len(s['normalized']['components'])==2


from tests.test_unified_finance_api import workspace


def test_costs_staged_and_formula_recomputed_per_order(workspace):
    from tests import test_unified_finance_order_rules as t
    from tests.test_unified_finance_income_policy import policy as income
    raw=t._base_raw([t._order('1001')])
    base=t.build_snapshot(source=raw, income_settings=income())
    before=deepcopy(base)
    proof=policy.Evidence(base).anchor('1001','parts')
    rows,_,_=inputs()
    items=[dict(zip(policy.ITEM_FIELDS,['1001','2026-07','配件核定值','配件',400,300,'原件',proof]))]
    parsed=policy.parse(rows,items,policy.digest(policy.canonical_records(items)))
    s=t.build_snapshot(source=raw, income_settings=income()|parsed)
    source=deepcopy(s)
    result=t.calculate(s)
    assert s==source and base==before
    costs=result['datasets']['cost_resolutions']
    assert costs[0]['effective_cents']==30000 and costs[0]['status']=='已采用'
    calc=t.FormulaCalculation(t.MemoryFeishu(),'b1')
    t.install_extension_inputs(calc)
    calc.install()
    t.install_extensions(calc)
    data={k:v['records'] for k,v in calc.write_inputs(result,write=False).items()}
    for k,ext in t.build_extension_rows(calc,result,s).items():
        merged={r['记录编号']:r for r in data.get(k,[])}
        for row in ext:
            merged.setdefault(row['记录编号'],{}).update(row)
        data[k]=list(merged.values())
    order=data['calculation_02'][0]
    assert order['允许人工模式']==0 and order['逐项核定']==1
    formula=calc.formulas['calculation_02:规则核算商品分']
    value=t.eval_feishu_formula(formula,'calculation_02',order,data,calc.formulas)
    assert value==290000
    bid=workspace.seed(datasets={'input_parameter_snapshot':s['normalized']['parameter_snapshot'],
        'input_orders':s['normalized']['orders'],'cost_resolutions':costs})
    response=workspace.client.get(f'/api/unified-finance/batches/{bid}/parameters',headers=workspace.headers())
    assert response.status_code==200
    assert response.json()['costs']==costs
    assert response.json()['cost_switches']['配件核定值']


def test_only_the_reviewed_nonblocking_reserve_moves():
    s=fixture('product_formula_adjustment')
    n=s['normalized']
    n['gaps'].append(dict(code='historical_product_formula_difference',blocking=False,
        reserve_cents=500,component_id='a:product_formula_adjustment',observed_amount_cents=500))
    decide(s,'product_formula_adjustment','样品改按实账',target=0)
    assert policy.apply(s)[0]['status']=='已采用'
    assert n['gaps'][0]['reserve_cents']==0 and n['gaps'][0]['observed_amount_cents']==500


@pytest.mark.parametrize("case", ["ok","refund","new_payment","note","actual_parts","old_charge",
                                  "estimate","bad","zero","negative","changed_qty","other_rule","pause"])
def test_parts_review_after_new_install_payment(case):
    s = fixture("parts")
    raw = s["tables"]["orders"][0]
    raw.update(est_parts="2.80", actual_install="1" if case == "old_charge" else None)
    n = s["normalized"]
    d = decide(s, rule="补差单" if case=="other_rule" else "配件核定值")
    raw["actual_install"] = "89.00"
    if case == "refund": n["refunds"] = [dict(id="r",order_id="a",amount_cents=20)]
    if case == "new_payment": n["allocations"] = [dict(id="p",component_id="a:parts",amount_cents=1)]
    if case == "note": raw["remark"] = "新备注"
    if case == "actual_parts": raw["actual_parts"] = "2.80"
    if case == "estimate": raw["est_parts"] = "2.81"
    if case == "bad": raw["actual_install"] = "未知"
    if case == "zero": raw["actual_install"] = 0
    if case == "negative": raw["actual_install"] = -1
    if case == "changed_qty": raw["qty"] = 2
    if case == "pause": n["cost_policy"]["switches"][d["rule"]] = False
    before = deepcopy(raw)
    result = policy.apply(s)
    assert result[0]["status"] == ("已采用" if case == "ok" else "暂停" if case == "pause" else "待复核")
    assert n["components"][0]["estimate_cents"] == (280 if case == "ok" else 500)
    assert before == raw
