"""Coverage projections cannot alter costs or quietly invent payment matches."""
from copy import deepcopy
import pytest
from app.services import unified_finance_cost_tables as ct
from app.services.unified_finance_engine import calculate
from app.services.unified_finance_catalog import get_catalog
from app.services.unified_finance_projection import rows_for
from app.services.unified_finance_formula_extensions import build_extension_rows, expected_extension_values
from tests.test_unified_finance_formula_extensions import calculation
from tests.test_unified_finance_engine import snapshot, order, component, actual, account, cash, payment, allocation


@pytest.mark.parametrize('final,amount,cost', [(False,4000,10000),(True,4000,4000),(True,14000,14000)])
def test_existing_formula_coverage_and_no_second_payment_cost(final, amount, cost):
    source=snapshot(orders=[order()],accounts=[account()],cash_events=[cash(amount=-amount)],
        payments=[payment()],allocations=[allocation(amount=amount)],
        components=[component(category='parts',actuals=[actual(amount=amount,final=final)])])
    before=deepcopy(source);result=calculate(source)
    row=result['datasets']['cost_coverage'][0]
    assert source==before and row['cost_cents']==cost
    assert row['estimate_cents']-row['replaced_estimate_cents']+row['actual_cents']==cost
    assert len(result['datasets']['components'])==1
    calc=calculation();inputs=build_extension_rows(calc,result,source)
    assert len(inputs['coverage_parts'])==1
    assert not any(name in inputs['coverage_parts'][0] for name in ct.MONEY)
    assert expected_extension_values(calc,result)['coverage_parts']['42:'+row['id']]['最终扣费']==cost
    formula=calc.formulas['coverage_parts:最终扣费']
    assert 'calculation_01' in formula and 'foundation_12' not in formula


def test_partial_quantity_and_cross_month_payment_keep_original_cost_month():
    source=snapshot(orders=[order()],cash_events=[cash(amount=-4000,date='2026-12-01')],
        payments=[payment()],allocations=[allocation(amount=4000)],
        components=[component(category='parts',quantity=3,estimate=10001,actuals=[actual(quantity=1,amount=2000)])])
    result=calculate(source);rows=result['datasets']['cost_coverage']
    assert len(rows)==2 and {r['month'] for r in rows}=={'2026-11'}
    assert sum(r['cost_cents'] for r in rows)==result['datasets']['components'][0]['cost_cents']
    assert sum(r['coverage_quantity'] for r in rows)==3
    assert sum(bool(r['actual_ids']) for r in rows)==1


def test_all_categories_partition_once_and_unknowns_not_lost():
    categories=['parts','aftersales','logistics','packing','房租','人工费用','future-category']
    source=snapshot(orders=[order()],components=[component(str(i),category=c) for i,c in enumerate(categories)])
    result=calculate(source);specs=[s for s in get_catalog()['support_tables'] if s['table_key'] in ct.TABLES]
    projected=[r for s in specs for r in rows_for(s,source,result)]
    assert len(specs)==14 and len(projected)==len(categories)
    assert len({r['id'] for r in projected})==len(projected)
    assert sum(r['cost_cents'] for r in projected)==sum(r['cost_cents'] for r in result['datasets']['components'])
    assert next(r for r in projected if r['category']=='future-category')['group']=='pending'


def test_unknown_estimate_remains_unknown_and_zero_actual_is_valid():
    source=snapshot(orders=[order()],components=[component(category='parts',estimate=None,actuals=[actual(amount=0)])])
    result=calculate(source);row=result['datasets']['cost_coverage'][0]
    assert row['estimate_cents'] is None and row['replaced_estimate_cents'] is None
    assert row['actual_cents']==0 and row['cost_cents']==0
    calc=calculation();values=ct.build_rows(calc,result)['coverage_parts'][0]
    assert values['原预估已知']==0 and values['最终扣费已知']==1
    assert '待核金额' in calc.formulas['coverage_parts:原预估']


def test_duplicate_coverage_identity_rejected_and_empty_tables_connected():
    result=calculate(snapshot(orders=[order()],components=[component(category='parts')]))
    result['formula_rows']*=2
    with pytest.raises(ValueError,match='cost_coverage_identity_duplicate'):ct.attach(result,{})
    empty=calculate(snapshot());calc=calculation()
    assert set(ct.build_rows(calc,empty))==set(ct.TABLES)
    assert all(not rows for rows in ct.build_rows(calc,empty).values())
