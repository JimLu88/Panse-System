"""Independent inventory-to-actual formula joins; no Feishu network writes."""
import copy
from types import SimpleNamespace

import pytest

from app.services.unified_finance_engine import calculate
from app.services.unified_finance_inventory import TABLE,build_inventory_rows,install_inventory_formulas,digest
from app.services.unified_finance_inventory_bridge import install_inventory_bridge,bind_inventory_actuals,expected_inventory_actuals
from app.services.unified_finance_formulas import FormulaCalculation
from app.services.unified_finance_formula_extensions import install_extension_inputs,install_extensions,build_extension_rows,expected_extension_values
from app.services.unified_finance_schema import SPECIAL
from tests.test_unified_finance_formula_extensions import Client
from tests.test_unified_finance_inventory import integrated_inventory_snapshot,independent_formula_values


def calculation():
    client=Client()
    calc=FormulaCalculation(client,42,prepared_fields={key:client.fields(key) for key in SPECIAL})
    install_extension_inputs(calc)
    install_inventory_formulas(calc)
    install_inventory_bridge(calc)
    calc.install()
    install_extensions(calc)
    return calc


@pytest.mark.parametrize('returned,late,total_cost',[(False,False,1600),(True,False,1400),(True,True,1600)])
def test_native_formula_operands_flow_through_one_actual_join_and_leave_uncovered_estimate(returned,late,total_cost):
    previous=calculate(integrated_inventory_snapshot(returned=returned))['inventory'] if late else None
    snapshot=integrated_inventory_snapshot(returned=returned,late=late,previous=previous)
    result=calculate(snapshot);calc=calculation()
    rows={key:value['records'] for key,value in calc.write_inputs(result,write=False).items()}
    extension=build_extension_rows(calc,result,snapshot)
    inventory_values=independent_formula_values(extension[TABLE])
    actual_rows=rows['foundation_13']
    assert len(actual_rows)==1 and actual_rows[0]['使用库存公式']==1
    assert actual_rows[0]['实际分']==0  # Python's final inventory cost is not sent as an input amount.
    calculated_actuals={}
    for row in actual_rows:
        dependencies=row['库存领用依赖']
        matched=[candidate for candidate in extension[TABLE] if candidate['批次']==row['批次']
            and '|'+candidate['原标识']+'|' in dependencies]
        assert {candidate['业务类型'] for candidate in matched} <= {'issue','return'}
        assert all(inventory_values[candidate['记录编号']] is not None for candidate in matched)
        calculated_actuals[row['记录编号']]=sum(inventory_values[candidate['记录编号']] for candidate in matched)
    expected=expected_inventory_actuals(calc)['foundation_13']
    assert calculated_actuals=={key:value['核算实际分'] for key,value in expected.items()}
    span_costs=[]
    for span in rows['calculation_01']:
        total=max(span['原预估分'],span['保守分']);quantity=span['总数量']
        base,remainder=divmod(total,quantity)
        estimate=base*span['数量']+min(span['开始']+span['数量'],remainder)-min(span['开始'],remainder)
        actual=sum(calculated_actuals[a['记录编号']] for a in actual_rows if a['覆盖编号']==span['记录编号'])
        span_costs.append(actual if span['完结'] else max(estimate,actual))
    assert sorted(span_costs)==sorted([total_cost-1000,1000])
    assert sum(span_costs)==result['totals']['cost_cents']==total_cost
    field_id=calc.fields['foundation_13']['核算实际分']['field_id']
    assert field_id in calc.formulas['calculation_01:实际分']
    expr=calc.formulas['foundation_13:核算实际分']
    assert 'CONTAINTEXT' in expr and calc.fields[TABLE]['原标识']['field_id'] in expr
    assert expected_extension_values(calc,result)['foundation_13']==expected


def test_existing_manual_actual_keeps_original_money_and_does_not_add_inventory_formula():
    snapshot=integrated_inventory_snapshot()
    component=snapshot['normalized']['components'][0]
    component['actuals']=[{'id':'manual','start':0,'quantity':1,'amount_cents':600,'final':True,
        'evidence':{'source':'orders.parts_override'}}]
    snapshot['inventory_evidence']['cost_coverage'][0]['component_hash']=digest(component)
    result=calculate(snapshot);calc=calculation()
    rows=calc.write_inputs(result,write=False)['foundation_13']['records']
    assert rows[0]['使用库存公式']==0 and rows[0]['实际分']==600
    assert rows[0]['库存领用依赖']=='' and result['totals']['cost_cents']==1600


@pytest.mark.parametrize('change,error',[
    (lambda result: result['inventory_coverage'][0].update(claim_ids=['not-there']),'claim_missing'),
    (lambda result: result['inventory_coverage'][0].update(claim_ids=['bad|id']),'claim_missing'),
    (lambda result: result['inventory_coverage'][0].update(actual_ids=['one','two']),'scope_invalid'),
    (lambda result: result['inventory_coverage'].append(copy.deepcopy(result['inventory_coverage'][0])),'reused'),
])
def test_inventory_bridge_does_not_accept_missing_ambiguous_or_reused_joins(change,error):
    result=calculate(integrated_inventory_snapshot());change(result)
    calc=calculation()
    with pytest.raises(ValueError,match=error):
        calc.write_inputs(result,write=False)


def test_main_finance_result_without_inventory_does_not_become_inventory_formula_rows():
    snapshot=integrated_inventory_snapshot()
    snapshot.pop('inventory_policy');snapshot.pop('inventory_evidence')
    result=calculate(snapshot);calc=calculation()
    assert result['formula_rows']
    direct=build_inventory_rows(calc,result,snapshot)
    assert direct=={TABLE:[],'foundation_20':[]}
    extended=build_extension_rows(calc,result,snapshot)
    assert extended[TABLE]==[] and extended['foundation_20']==[]


def test_unconfirmed_inventory_never_enters_actual_bridge_as_zero_cost():
    snapshot=integrated_inventory_snapshot();snapshot['inventory_evidence']['openings']=[]
    result=calculate(snapshot);calc=calculation()
    actuals=calc.write_inputs(result,write=False)['foundation_13']['records']
    assert actuals==[]
    assert result['totals']['cost_cents']==2000 and not result['can_publish']
