"""Accounting counterexamples for the visible cost and clearing tables."""
from copy import deepcopy
from decimal import Decimal
import pytest
from app.services.unified_finance_source import build_snapshot
from app.services.unified_finance_engine import calculate
from app.services.unified_finance_calculation_center import build_rows, expected_values, formula_register, FIELD_SCALES
from tests.test_unified_finance_settlement_evidence import source, order, flow
from tests.test_unified_finance_engine import snapshot, component, actual, order as fact_order
from tests.test_unified_finance_formula_extensions import calculation


@pytest.mark.parametrize('code',['factory_payment','logistics','install','packing_payment','parts','aftersales','tax','salary','rent'])
def test_unallocated_payment_preserves_order_estimate_without_new_profit_cost(code):
    raw=source(orders=[order()]); original=calculate(build_snapshot(source=raw))
    raw['tables']['alipay_flows']=[flow(reconciliation_type=code)]
    updated=calculate(build_snapshot(source=raw))
    assert updated['totals']['cost_cents']==original['totals']['cost_cents']
    pending=updated['datasets']['pending_clearings']
    assert len(pending)==1 and pending[0]['pending_cents']==15000
    assert pending[0]['profit_added_cents']==0 and pending[0]['needs_review']
    assert not updated['can_publish']
    assert updated['datasets']['cash_treatment'][0]['pending_cents']==15000
    assert updated['totals']['outstanding_cents'] is None


def test_confirmed_extra_expense_is_still_counted_and_cash_import_is_not_doubled():
    base=source(orders=[order()]); before=calculate(build_snapshot(source=base))
    raw=deepcopy(base);raw['tables']['alipay_flows']=[flow(reconciliation_type='ai_software',amount='-100')]
    raw['tables']['daily_operations']=[{'id':1,'record_date':'2026-07-02','amount':'100','category':'AI与软件','alipay_flow_no':'TX1'}]
    r=calculate(build_snapshot(source=raw))
    assert r['totals']['cost_cents']-before['totals']['cost_cents']==10000
    assert not r['datasets']['pending_clearings']


@pytest.mark.parametrize('amount,final,expected',[(4000,False,10000),(4000,True,4000),(14000,False,14000),(14000,True,14000)])
def test_formula_table_replacement_matches_cost_not_cost_plus_payment(amount,final,expected):
    r=calculate(snapshot(orders=[fact_order()],components=[component(actuals=[actual(amount=amount,final=final)])]))
    row=r['datasets']['category_months'][0]
    assert row['cost_cents']==expected
    assert row['estimate_cents']-row['replaced_estimate_cents']+row['actual_cents']==expected
    assert row['pending_cents']==0


def test_two_months_same_category_do_not_cross_replace_or_omit_fixed_cost():
    s=snapshot(orders=[fact_order(),fact_order('o2',month='2026-12')],components=[
        component('c1'),component('c2',order_id='o2',month='2026-12',actuals=[actual(amount=8000)])])
    r=calculate(s); rows=r['datasets']['category_months']
    assert [(x['month'],x['cost_cents']) for x in rows]==[('2026-11',10000),('2026-12',8000)]
    calc=calculation();f=calc.formulas['calculation_10:应扣费用分']
    assert f.count('CurrentValue')>=3 and 'calculation_01' in f


def test_formula_operands_and_live_register_cover_every_installed_expression():
    raw=build_snapshot(source=source(orders=[order()],alipay_flows=[flow()]))
    r=calculate(raw);calc=calculation(); inputs=build_rows(calc,r)
    assert inputs['foundation_25'][0]['待核金额分']==15000
    assert not any('应扣费用分' in row for row in inputs['calculation_10'])
    registered=formula_register(calc)
    assert {row['installed_expression'] for row in registered}==set(calc.formulas.values())
    expected=expected_values(calc,r)
    for fields in expected['calculation_10'].values():
        assert fields['应扣费用']==fields['应扣费用分']
    assert FIELD_SCALES['calculation_10']['应扣费用']==100


def test_formula_register_schema_covers_actual_projection_fields():
    from app.services.unified_finance_schema import SPECIAL
    from app.services.unified_finance_directory import _fields
    from app.services.unified_finance_calculation_center import POLICY_ROWS
    declared={f['field_name'] for f in SPECIAL['control_07']}
    for row in POLICY_ROWS+[{'id':'expression','name':'费用合计','formula':'SUM([费用])','category':'公式'}]:
        projected={**_fields(row,'control_07',27),'计算方式':row['formula']}
        assert set(projected)<=declared
    assert {'日期','来源编号','你的备注'}<=declared


def test_undated_bank_and_separate_deposits_preserved_not_today_cash():
    raw=source(account_balances=[{'id':1,'account_name':'银行','period_year':2026,'period_month':7,'closing_balance':'30000'}],
        shop_deposits=[{'id':1,'shop_name':'店铺A','platform':'淘宝','amount':'5000'},
                       {'id':2,'shop_name':'店铺B','platform':'淘宝','amount':'1000'}])
    r=calculate(build_snapshot(source=raw)); accounts=r['datasets']['accounts']
    assert sum(a['balance_cents'] for a in accounts)==3600000
    assert len(accounts)==3 and all(a['as_of'] is None for a in accounts)
    assert r['totals']['available_cents'] is None


def test_explicit_prior_user_primary_decision_survives_without_a_second_furniture_cost():
    raw=source(orders=[order(order_no='123456789012'),order(id=2,order_no='223456789012',
        actual_cost='0',actual_parts='0',actual_packing='0',actual_logistics='0',actual_install='0',
        remark='追加上柜定制(用户裁定2026-07-14: 成本归主单123456789012)')])
    s=build_snapshot(source=raw)
    child=[c for c in s['normalized']['components'] if c['order_id']=='223456789012']
    assert {c['category'] for c in child}=={'transferred_product_cost','platform','tax'}
    assert child[0]['estimate_cents']==0


def test_historical_readonly_snapshot_remains_unchanged():
    raw=source(orders=[order()],alipay_flows=[flow()]); before=deepcopy(raw)
    s=build_snapshot(source=raw);frozen=deepcopy(s);calculate(s)
    assert raw==before and s==frozen


def test_unknown_amounts_remain_visible_unknown_in_currency_columns():
    calc=calculation()
    for name in ('原预估','实际费用','替换预估','应扣费用','待核销','风险上限'):
        expression=calc.formulas['calculation_10:'+name]
        assert expression.startswith('IF(') and '"待核金额"' in expression
    assert '"待核金额"' in calc.formulas['foundation_25:待核金额']


@pytest.mark.parametrize('bad_value',[-1,True,'100',1.5])
def test_invalid_pending_amount_cannot_become_zero_or_a_discount(bad_value):
    from app.services.unified_finance_calculation_center import attach
    result={'formula_rows':[], 'datasets':{}}
    with pytest.raises(ValueError,match='pending_clearing_amount_invalid'):
        attach(result,{'normalized':{'period_expense_candidates':[
            {'id':'p','month':'2026-07','amount_cents':bad_value}]}})


def test_duplicate_pending_id_cannot_be_summed_twice():
    from app.services.unified_finance_calculation_center import attach
    row={'id':'p','month':'2026-07','amount_cents':100}
    with pytest.raises(ValueError,match='pending_clearing_identity_duplicate'):
        attach({'formula_rows':[], 'datasets':{}},{'normalized':{'period_expense_candidates':[row,row]}})


def test_unknown_pending_amount_is_not_zero_or_cleared():
    from app.services.unified_finance_calculation_center import attach
    result={'formula_rows':[], 'datasets':{}}
    attach(result,{'normalized':{'period_expense_candidates':[
        {'id':'p','month':'2026-07','amount_cents':None}]}})
    row=result['datasets']['category_months'][0]
    assert row['pending_cents'] is None and row['needs_review']


def confirmed_freight_source():
    raw=source(orders=[order(actual_logistics='30',remark=
        '用户确认：顺丰运费30元，关联支付宝流水2026081723001422051400055839。')])
    oid=raw['tables']['orders'][0]['order_no']
    raw['tables']['alipay_flows']=[flow(amount='-30',reconciliation_type='logistics',
        reconciliation_status='matched',platform_order_no=oid,transaction_no='2026081723001422051400055839')]
    return raw


def test_prior_confirmed_freight_replaces_estimate_and_clears_same_payment_once():
    raw=confirmed_freight_source()
    result=calculate(build_snapshot(source=raw))
    component=next(c for c in result['datasets']['components'] if c['category']=='logistics')
    assert component['cost_cents']==3000 and component['paid_cents']==3000
    assert not result['datasets']['pending_clearings']


@pytest.mark.parametrize('bad', ['other_order','duplicate_flow','no_confirmation','wrong_amount','future','retracted'])
def test_ambiguous_freight_does_not_replace_estimate(bad):
    from app.services.unified_finance_settlement_evidence import confirmed_service_payment
    raw=confirmed_freight_source();tables=raw['tables'];o=tables['orders'][0];f=tables['alipay_flows'][0]
    if bad=='other_order':f['platform_order_no']='999999999999999'
    elif bad=='duplicate_flow':tables['alipay_flows'].append(deepcopy(f))
    elif bad=='no_confirmation':o['remark']=o['remark'].replace('用户确认','待核')
    elif bad=='wrong_amount':f['amount']='-29'
    elif bad=='future':f['transaction_time']='2027-01-01'
    elif bad=='retracted':o['remark']+='这条确认错误待核。'
    assert confirmed_service_payment(tables,o,'logistics',3000,'2026-12-04') is None


def test_pending_sheet_subtracts_paid_share_from_real_cash_in_feishu():
    from tests.test_unified_finance_purchase_evidence import rock_receipt
    snap=build_snapshot(source=rock_receipt())
    result=calculate(snap)
    calc=calculation()
    rows=build_rows(calc,result,snap)
    row,=rows['foundation_25']
    assert row['待核金额分']==132000 and row['原流水关联']=='alipay:1'
    assert rows['foundation_12'][0]['原流水关联']==row['原流水关联']
    expr=calc.formulas['foundation_25:复核余款分']
    assert 'calculation_16' in expr and 'foundation_12' in expr and 'MAX(' not in expr
    assert expected_values(calc,result)['foundation_25'][row['记录编号']]['复核余款分']==110000
    assert calc.fields['foundation_25']['复核余款分']['field_id'] in calc.formulas['calculation_10:待核销分']


def test_factory_proof_rows_preserve_original_amounts_and_reject_duplicates():
    snap=build_snapshot(source=source(orders=[order()],alipay_flows=[flow()]))
    result=calculate(snap)
    row,=result['datasets']['pending_clearings']
    proof={'amount_cents':4000,'source_id':'factory_settlement_payments:1'}
    line={'cash_event_id':row['cash_event_id'],'month':row['month'],'evidence':[proof],
          'treatment':'existing_accrual_settlement_not_new_expense'}
    snap['normalized']['period_expense_candidates'].append(line)
    calc=calculation()
    entry,=build_rows(calc,result,snap)['foundation_12']
    assert entry['账单核销分']==4000 and entry['付款分']==0 and entry['原流水关联']==row['cash_event_id']
    line['evidence'].append(proof)
    with pytest.raises(ValueError,match='账单核销原件'):
        build_rows(calc,result,snap)
