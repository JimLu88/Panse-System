from copy import deepcopy

import pytest

from tests.test_unified_finance_source import make_source, order
from tests.test_unified_finance_price_formulas import Calc
from app.services.unified_finance_source import build_snapshot
from app.services.unified_finance_price_formulas import build_price_rows, expected_price_values


def source(**changes):
    o=order(est_parts='108', parts_override={'岩板':100,'金属把手':8}, theoretical_cost='304')
    o.update(changes)
    return make_source(orders=[o],pricing_sku_version=[dict(id=4,sku_code='SKU1',
        period_start='2026-01-01',period_end='2026-06-01',wood_cost='100',external_parts_cost='124',
        packaging_cost='10',logistics_cost='30',install_cost='40',physical_cost='304')])


def test_saved_itemized_parts_override_wins_without_promoting_estimate_to_actual():
    raw=source(); before=deepcopy(raw)
    snap=build_snapshot(source=raw);n=snap['normalized']
    parts=next(r for r in n['components'] if r['category']=='parts')
    assert parts['estimate_cents']==10800 and parts['actuals']==[]
    assert parts['source_basis']['estimate_formula_id']=='price:O1:manual_parts'
    assert not any(r['category']=='product_formula_adjustment' for r in n['components'])
    # Original SKU and business rows are preserved separately.
    assert raw==before and n['price_snapshots'][0]['unit_components_cents']['parts']==12400
    calc=Calc();build_price_rows(calc,{},snap)
    assert expected_price_values(calc,{})['calculation_07']['B:price:O1:manual_parts']['核算分']==10800


@pytest.mark.parametrize('change',[
    {'parts_override':None}, {'est_parts':'109'}, {'qty':2},
    {'parts_override':{'岩板':100,'金属把手':-8}},
    {'parts_override':{'岩板':100,'金属把手':8,'unknown_amount':{'value':1}}},
])
def test_incomplete_or_ambiguous_override_is_not_applied(change):
    n=build_snapshot(source=source(**change))['normalized']
    assert not any(r['id']=='price:O1:manual_parts' for r in n['price_formula_rows'])


def test_existing_product_formula_discrepancy_is_still_reserved():
    raw=source();raw['tables']['pricing_sku_version'][0]['physical_cost']='350'
    n=build_snapshot(source=raw)['normalized']
    residual=next(r for r in n['components'] if r['category']=='product_formula_adjustment')
    assert residual['estimate_cents']==4600  # old 350-304, not a new 16-yuan expense


def test_verified_actual_requires_its_existing_explicit_confirmation():
    raw=source(actual_parts='108')
    n=build_snapshot(source=raw)['normalized']
    assert next(r for r in n['components'] if r['category']=='parts')['actuals']==[]
    raw['tables']['orders'][0]['parts_override']['parts_total_confirmed']=True
    n=build_snapshot(source=raw)['normalized']
    assert next(r for r in n['components'] if r['category']=='parts')['actuals'][0]['amount_cents']==10800
