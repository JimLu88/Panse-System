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


def cancelled_review():
    from tests import test_unified_finance_order_rules as t
    from tests.test_unified_finance_income_policy import policy as income
    order = t._order('1001', status='cancelled', paid_amount='0', actual_parts='400',
                     actual_cost=None, actual_packing=None, actual_install=None,
                     actual_logistics=None, actual_freight=None, tracking_no='')
    raw = t._base_raw([order])
    raw['tables'].update(
        order_details=[dict(id=1,order_no='1001',sub_order_no='a',qty=1,line_status='cancelled',
                            bom_material_code=None)],
        order_accessory_items=[dict(id=2,order_id=1001,order_no='1001',source='bom',
                                    material_code='m1',status='未采购',is_factory_provided=False,qty_required=1)],
        factory_orders=[dict(id=3,platform_order_no='1001',payment_status='unpaid')],
        purchase_cost_links=[],part_purchases=[],after_sales=[],order_settlements=[],
        factory_recon_items=[],packing_bills=[],logistics_bills=[],wanshifu_orders=[])
    s = t.build_snapshot(source=raw, income_settings=income())
    proof = policy.cancelled_parts_anchor(s,'1001','已查撤单及采购')
    items = [dict(zip(policy.ITEM_FIELDS,['1001','2026-07','配件核定值','配件',400,0,'已查撤单及采购',proof]))]
    rules,_,_ = inputs()
    settings = policy.parse(rules,items,policy.digest(policy.canonical_records(items)))
    return t.build_snapshot(source=raw,income_settings=income()|settings)


def test_cancelled_parts_only_by_feishu_review(workspace):
    from tests import test_unified_finance_order_rules as t
    s = cancelled_review()
    old = deepcopy(s)
    result = t.calculate(s)
    assert s == old
    review, = result['datasets']['cost_resolutions']
    assert review['status']=='已采用' and review['effective_cents']==0
    assert not any(x['code']=='inactive_order_incurred_cost' for x in result['datasets']['exceptions'])
    calc = t.FormulaCalculation(t.MemoryFeishu(),'b1')
    t.install_extension_inputs(calc)
    calc.install()
    t.install_extensions(calc)
    data = {k:v['records'] for k,v in calc.write_inputs(result,write=False).items()}
    row, = [r for r in data['calculation_01'] if r['逐项核定']]
    assert row['原预估分']==row['保守分']==40000 and row['核定总额分']==0
    assert t.eval_feishu_formula(calc.formulas['calculation_01:核算分'],'calculation_01',row,data,calc.formulas)==0


@pytest.mark.parametrize('mutation', [
    'purchase','goods','accessory','supplier','amount','paid','split','missing','receipt',
    'rebuy','factory','aftersales','basis','inactive','month','target','actual','tracking',
    'settled','allocation','proof','logistics','service','packing','another_order',
])
def test_cancelled_parts_conflict_preserves_reserve(mutation):
    s = cancelled_review()
    n,t = s['normalized'],s['tables']
    d, = n['cost_policy']['records']
    item = next(c for c in n['components'] if c['id']=='inactive-cost:1001:parts')
    if mutation=='purchase': t['part_purchases'].append(dict(related_order_no='1002,1001'))
    if mutation=='goods': t['order_details'][0]['line_status']='sent'
    if mutation=='accessory': t['order_accessory_items'][0]['part_purchase_id']=3
    if mutation=='supplier': t['purchase_cost_links'].append(dict(order_id=1001))
    if mutation=='amount': t['orders'][0]['est_parts']='399'
    if mutation=='paid': t['orders'][0]['paid_amount']='1'
    if mutation=='split': t['order_accessory_items'][0]['qty_required']=2
    if mutation=='missing': del t['purchase_cost_links']
    if mutation=='receipt': t['alipay_flows'].append(dict(platform_order_no='1001'))
    if mutation=='rebuy': t['orders'][0]['status']='signed'
    if mutation=='factory': t['factory_orders'][0]['payment_status']='paid'
    if mutation=='aftersales': t['after_sales'].append(dict(platform_order_no='1001'))
    if mutation=='basis': d['basis']='依据变化'
    if mutation=='inactive': n['cost_policy']['switches']['配件核定值']=False
    if mutation=='month': d['month']='2026-06'
    if mutation=='target': d['target']=1
    if mutation=='actual': item['actuals']=[dict(id='a',amount_cents=100)]
    if mutation=='tracking': t['orders'][0]['tracking_no']='issued'
    if mutation=='settled': t['order_settlements'].append(dict(order_no='1001'))
    if mutation=='allocation': n['allocations'].append(dict(component_id=item['id'],amount_cents=1))
    if mutation=='proof': d['proof']='b'*64
    if mutation=='logistics': t['logistics_bills'].append(dict(order_no='1001'))
    if mutation=='service': t['wanshifu_orders'].append(dict(matched_order_no='1001'))
    if mutation=='packing': t['packing_bills'].append(dict(matched_order_no='1001'))
    if mutation=='another_order': t['orders'].append(dict(t['orders'][0]))
    row, = policy.apply(s)
    assert row['status']==('暂停' if mutation=='inactive' else '待复核')
    assert item['estimate_cents']==item['conservative_cents']==40000
    assert any(g['code']=='inactive_order_incurred_cost' for g in n['gaps'])


def _rebook_snapshot():
    from tests import test_unified_finance_order_rules as t
    from tests.test_unified_finance_income_policy import policy as income
    shared = dict(actual_install='65', install_fee='65', est_install='90', tracking_no='TRACK123',
                  install_ticket_no='P001', actual_parts=None, actual_cost=None,
                  actual_packing=None, actual_logistics=None, actual_freight=None)
    raw = t._base_raw([t._order('1001', status='cancelled', refund_amount='5000', **shared),
                       t._order('1002', status='signed', refund_amount='0', **shared)])
    raw['tables']['wanshifu_orders'] = [dict(id=77, matched_order_no='1001', wsf_order_no='P001',
        remark='1001', match_method='remark', status='交易成功', service_type='家具|安装',
        net_amount='65', finished_time='2026-07-20T12:00:00')]
    s = t.build_snapshot(source=raw, income_settings=income())
    basis = '已确认退款重拍，一次首装'
    proof = policy.rebook_install_anchor(s,'1001','1002',basis)
    items = [dict(zip(policy.ITEM_FIELDS,[oid,'2026-07','打包与送装','安装',old,new,basis,proof]))
             for oid,old,new in [('1001',65,0),('1002',90,65)]]
    rules,_,_=inputs()
    settings=policy.parse(rules,items,policy.digest(policy.canonical_records(items)))
    return t.build_snapshot(source=raw,income_settings=income()|settings)


def test_rebook_install_pair_formula_and_source(workspace):
    from tests import test_unified_finance_order_rules as t
    s = _rebook_snapshot()
    before = deepcopy(s)
    result = t.calculate(s)
    assert before == s
    reviews = result['datasets']['cost_resolutions']
    assert sorted(r['effective_cents'] for r in reviews)==[0,6500]
    assert all(r['status']=='已采用' for r in reviews)
    assert not any(x['code']=='inactive_order_incurred_cost' for x in result['datasets']['exceptions'])
    calc = t.FormulaCalculation(t.MemoryFeishu(),'b1')
    t.install_extension_inputs(calc)
    calc.install()
    t.install_extensions(calc)
    data = {k:v['records'] for k,v in calc.write_inputs(result,write=False).items()}
    rows = [r for r in data['calculation_01'] if r['逐项核定']]
    assert sorted(t.eval_feishu_formula(calc.formulas['calculation_01:核算分'],'calculation_01',
                                        r,data,calc.formulas) for r in rows)==[0,6500]


@pytest.mark.parametrize('case',[
    'old_only','live_only','new_refund','new_payment','paid_inactive','additional_service',
    'more_orders','missing_ticket','wrong_fee','wrong_month','wrong_before','wrong_target',
    'bad_anchor','cancelled_service','unverified','qty','sku','new_actual','new_tracking',
    'disabled','future','missing_refund','earlier_service','different_basis','wrong_old_target'])
def test_rebook_installs_are_atomic(case):
    s=_rebook_snapshot()
    n=s['normalized']
    a,b=n['cost_policy']['records']
    old,new=s['tables']['orders']
    bill,=s['tables']['wanshifu_orders']
    kept,=policy.Evidence(s).components['1002','install']
    if case=='old_only': n['cost_policy']['records']=[a]
    if case=='live_only': n['cost_policy']['records']=[b]
    if case=='new_refund': new['refund_amount']='1'
    if case in ('new_payment','paid_inactive'):
        cid = kept['id'] if case=='new_payment' else 'inactive-cost:1001:install'
        n.setdefault('allocations',[]).append(dict(component_id=cid,amount_cents=1))
    if case=='additional_service': s['tables']['wanshifu_orders'].append(dict(bill,id=78))
    if case=='more_orders': s['tables']['orders'].append(dict(new,id=3,order_no='1003'))
    if case=='missing_ticket': new['install_ticket_no']=None
    if case=='wrong_fee': bill['net_amount']='63'
    if case=='wrong_month': b['month']='2026-06'
    if case=='wrong_before': b['before']+=1
    if case=='wrong_target': b['target']=0
    if case=='wrong_old_target': a['target']=1
    if case=='bad_anchor': b['proof']='0'*64
    if case=='cancelled_service': bill['status']='交易关闭'
    if case=='unverified': s['installation_match_evidence']={}
    if case=='qty': new['qty']=2
    if case=='sku': new['sku_code']='new'
    if case=='new_tracking': new['tracking_no']='TRACK234'
    if case=='new_actual': kept['actuals'].append(dict(amount_cents=6500,final=True))
    if case=='disabled': n['cost_policy']['switches']['打包与送装']=False
    if case=='future': b['month']='2027-01'
    if case=='missing_refund': old['refund_amount']=None
    if case=='earlier_service': bill['finished_time']='2026-01-01'
    if case=='different_basis': a['basis']='新依据'
    before=deepcopy(n['components'])
    status={'disabled':'暂停','future':'未到月份'}.get(case,'待复核')
    assert {r['status'] for r in policy.apply(s)}=={status}
    assert n['components']==before
    assert any(g['code']=='inactive_order_incurred_cost' for g in n['gaps'])
