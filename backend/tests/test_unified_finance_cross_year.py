"""Report-year profit and as-of all-history cash have different scopes."""
import copy

import pytest
from sqlalchemy import select

from app.models.unified_finance import UnifiedFinanceRow
from app.services.unified_finance_engine import calculate
from app.services.unified_finance_formula_extensions import build_extension_rows, expected_extension_values
from app.services import unified_finance_store as store
from tests.test_unified_finance_engine import account, actual, component, order, receipt, snapshot
from tests.test_unified_finance_formula_extensions import calculation


def cross_year_source():
    value = snapshot(
        orders=[order('old', 100000, '2025-12'), order('new', 200000, '2026-12')],
        components=[component('old-cost', 40000, order_id='old', month='2025-12'),
                    component('new-cost', 80000, order_id='new', month='2026-12')],
        receivables=[receipt('old-receipt', order_id='old', received=30000),
                     receipt('new-receipt', order_id='new', received=120000)],
        accounts=[account(balance=500000)],
        cash_events=[{'id': 'old-payment', 'account_id': 'bank', 'date': '2025-12-31', 'amount_cents': -10000, 'kind': 'expense'},
                     {'id': 'new-payment', 'account_id': 'bank', 'date': '2026-12-02', 'amount_cents': -20000, 'kind': 'expense'}],
        payments=[{'id': 'p-old', 'cash_event_id': 'old-payment'}, {'id': 'p-new', 'cash_event_id': 'new-payment'}],
        allocations=[{'id': 'a-old', 'payment_id': 'p-old', 'component_id': 'old-cost', 'amount_cents': 10000},
                     {'id': 'a-new', 'payment_id': 'p-new', 'component_id': 'new-cost', 'amount_cents': 20000}])
    value['months'] = ['2026-12']
    value['scope'] = {'profit_year': 2026, 'history_mode': 'all_available_dated_facts'}
    return value


def test_prior_year_receivable_and_payable_count_in_cash_without_rebooking_profit():
    result = calculate(cross_year_source())
    assert result['can_publish']
    assert result['totals']['revenue_cents'] == 200000
    assert result['totals']['cost_cents'] == 80000
    assert result['totals']['profit_cents'] == 120000
    assert result['totals']['receivable_cents'] == 70000 + 80000
    assert result['totals']['outstanding_cents'] == 30000 + 60000
    assert result['totals']['remaining_cash_cents'] == 560000
    assert [r['month'] for r in result['datasets']['months']] == ['2026-12']
    assert {r['month']: r['profit_cents'] for r in result['datasets']['historical_months']} == {
        '2025-12': 60000, '2026-12': 120000}
    assert result['scope']['profit_months'] == ['2026-12']
    assert result['scope']['cash_as_of'] == '2026-12-03'


def test_late_prior_year_invoice_revises_old_month_and_cash_not_current_profit():
    source = cross_year_source()
    original = calculate(source)
    source['normalized']['components'][0]['actuals'] = [actual(amount=65000)]
    revised = calculate(source)
    assert revised['totals']['profit_cents'] == original['totals']['profit_cents'] == 120000
    assert revised['datasets']['historical_months'][0]['profit_cents'] == 35000
    assert revised['totals']['outstanding_cents'] == 55000 + 60000
    assert revised['totals']['remaining_cash_cents'] == 535000


def test_unknown_old_obligation_blocks_cash_but_does_not_erase_known_current_profit():
    source = cross_year_source()
    source['normalized']['components'][0]['estimate_cents'] = None
    result = calculate(source)
    assert result['totals']['profit_cents'] == 120000
    assert result['datasets']['historical_months'][0]['profit_cents'] is None
    assert result['totals']['outstanding_cents'] is None
    assert result['totals']['remaining_cash_cents'] is None
    assert not result['can_publish']


def test_empty_report_period_stays_empty_but_keeps_prior_obligations():
    source = cross_year_source(); source['months'] = []
    result = calculate(source)
    assert result['datasets']['months'] == []
    assert result['totals']['revenue_cents'] == result['totals']['profit_cents'] == 0
    assert result['totals']['remaining_cash_cents'] == 560000
    assert len(result['datasets']['historical_months']) == 2


def test_fixed_cost_cutoff_keeps_full_period_divisor_without_creating_future_debt():
    source = snapshot(accounts=[{**account(), 'as_of': '2026-02-28'}], fixed_expenses=[
        {'id': 'year-rent', 'category': '房租', 'start_month': '2026-01', 'end_month': '2026-12',
         'frequency': 'total', 'amount_cents': 4000000},
        {'id': 'future', 'category': '房租', 'start_month': '2027-01', 'end_month': '2027-12',
         'frequency': 'total', 'amount_cents': 4000000}])
    source['as_of'] = '2026-02-28'; source['months'] = ['2026-02']
    result = calculate(source)
    assert result['totals']['cost_cents'] == 333333
    assert result['totals']['outstanding_cents'] == 666666
    assert [r['month'] for r in result['datasets']['components']] == ['2026-01', '2026-02']
    assert all(r['estimate_denominator'] == 12 for r in result['formula_rows'])


def test_midyear_fixed_rule_activation_does_not_divide_yearly_price_by_remaining_months():
    source = snapshot(accounts=[{**account(), 'as_of': '2026-08-31'}], fixed_expenses=[
        {'id': 'rent-v1', 'category': '房租', 'start_month': '2026-01', 'end_month': '2026-12',
         'frequency': 'total', 'amount_cents': 4000000, 'active_from_month': '2026-01', 'active_until_month': '2026-06'},
        {'id': 'rent-v2', 'category': '房租', 'start_month': '2026-01', 'end_month': '2026-12',
         'frequency': 'total', 'amount_cents': 6000000, 'active_from_month': '2026-07', 'active_until_month': '2026-12'}])
    source['as_of'] = '2026-08-31'; source['months'] = ['2026-07', '2026-08']
    result = calculate(source)
    monthly = {r['month']: r['cost_cents'] for r in result['datasets']['historical_months']}
    assert monthly == {**{f'2026-{m:02}': 333333 for m in range(1, 7)}, '2026-07': 500000, '2026-08': 500000}
    assert result['totals']['cost_cents'] == 1000000
    assert result['totals']['outstanding_cents'] == 6 * 333333 + 1000000
    assert all(r['estimate_denominator'] == 12 for r in result['formula_rows'])


def test_old_fully_paid_and_received_order_has_no_remaining_cash_obligation():
    source = cross_year_source(); facts = source['normalized']
    facts['receivables'][0]['received_cents'] = 100000
    facts['cash_events'][0]['amount_cents'] = -40000
    facts['allocations'][0]['amount_cents'] = 40000
    result = calculate(source)
    assert result['totals']['receivable_cents'] == 80000
    assert result['totals']['outstanding_cents'] == 60000
    assert result['totals']['remaining_cash_cents'] == 520000
    assert result['totals']['profit_cents'] == 120000


def test_late_old_order_refund_keeps_original_profit_month_and_current_cash_liability():
    source = cross_year_source(); facts = source['normalized']
    facts['receivables'][0]['received_cents'] = 100000
    facts['refunds'] = [{'id': 'late-refund', 'order_id': 'old', 'month': '2025-12',
                        'event_date': '2026-12-02', 'amount_cents': 100000}]
    result = calculate(source)
    assert result['totals']['profit_cents'] == 120000
    assert result['datasets']['historical_months'][0]['revenue_cents'] == 0
    assert result['datasets']['historical_months'][0]['profit_cents'] == -40000
    assert result['totals']['refund_due_cents'] == 100000
    assert result['totals']['remaining_cash_cents'] == 390000


def test_cross_year_internal_transfer_reconciles_both_sides_without_profit_or_second_cost():
    source = snapshot(accounts=[
        {**account('company', 5000), 'as_of': '2026-01-02', 'opening_date': '2025-12-30', 'opening_cents': 10000},
        {**account('main', 5000), 'as_of': '2026-01-02', 'opening_date': '2025-12-30', 'opening_cents': 0}],
        cash_events=[
            {'id': 'out', 'account_id': 'company', 'date': '2025-12-31', 'amount_cents': -5000, 'kind': 'internal_transfer', 'transfer_id': 'cross-year'},
            {'id': 'in', 'account_id': 'main', 'date': '2026-01-01', 'amount_cents': 5000, 'kind': 'internal_transfer', 'transfer_id': 'cross-year'}])
    source['as_of'] = '2026-01-02'; source['months'] = ['2026-01']
    result = calculate(source)
    assert result['can_publish']
    assert result['totals']['profit_cents'] == result['totals']['cost_cents'] == 0
    assert result['totals']['remaining_cash_cents'] == 10000
    assert all(r['passed'] for r in result['datasets']['checks'])


def test_formula_rows_cover_old_month_but_monthly_and_cash_filters_have_distinct_scopes():
    source = cross_year_source(); result = calculate(source); calc = calculation()
    main = calc.write_inputs(result, write=False)
    extra = build_extension_rows(calc, result, source)
    expected = calc.expected_values(result)
    assert {r['月份'] for r in main['foundation_04']['records']} == {'2025-12', '2026-12'}
    assert {r['月份'] for r in main['calculation_04']['records']} == {'2025-12', '2026-12'}
    assert expected['calculation_04']['42:2025-12']['利润分'] == 60000
    assert expected['calculation_04']['42:2026-12']['利润分'] == 120000
    monthly_formula = calc.formulas['calculation_04:原收入分']
    assert calc.ref('foundation_04', '月份', True) + '=' + calc.ref('calculation_04', '月份') in monthly_formula
    expected_cash = expected_extension_values(calc, result)['calculation_06']
    assert expected_cash['42:forecast-total']['剩余流水分'] == 560000
    assert expected_cash['42:receivable:old-receipt']['核算待收分'] == 70000
    assert expected_cash['42:obligation:old-cost']['核算待付分'] == 30000
    assert any(r['月份'] == '2025-12' and r['类型'] == '应付' for r in extra['calculation_06'])
    assert calc.ref('calculation_06', '月份', True) not in calc.formulas['calculation_06:待付合计分']


def test_store_preserves_prior_snapshot_and_revised_old_month_in_new_batch(finance_db_session):
    db = finance_db_session; source = cross_year_source()
    old = store.stage(db, source, calculate(source)); old_id = old.id; db.commit()
    source = copy.deepcopy(source); source['source_version'] = 'late-invoice'
    source['normalized']['components'][0]['actuals'] = [actual(amount=65000)]
    new = store.stage(db, source, calculate(source)); db.commit()
    def historical(batch_id):
        return db.scalar(select(UnifiedFinanceRow).where(UnifiedFinanceRow.batch_id == batch_id,
            UnifiedFinanceRow.table_key == 'historical_months', UnifiedFinanceRow.row_id == '2025-12')).payload
    assert historical(old_id)['profit_cents'] == 60000
    assert historical(new.id)['profit_cents'] == 35000
    assert new.source_manifest['report_year'] == 2026
    assert new.source_manifest['scope']['profit_months'] == ['2026-12']
    assert new.source_manifest['counts']['historical_months'] == 2
    assert new.source_manifest['totals']['profit_cents'] == 120000


def test_old_cash_with_no_order_creates_unknown_old_month_not_zero_revenue():
    source = snapshot(orders=[order('new', 200000, '2026-12')],
        components=[component('new-cost', 80000, order_id='new', month='2026-12')],
        accounts=[account(balance=500000)], receivables=[receipt('new', order_id='new', received=200000)],
        cash_events=[{'id': 'old-unmatched', 'account_id': 'bank', 'date': '2025-12-31',
                      'amount_cents': 5000, 'kind': 'income'}],
        gaps=[{'id': 'missing-old-order', 'code': 'unmatched_cash_order', 'month': '2025-12',
               'message': '已见旧年收款，原订单缺失', 'blocking': True}])
    source['months'] = ['2026-12']
    result = calculate(source)
    old = next(r for r in result['datasets']['historical_months'] if r['month'] == '2025-12')
    assert old['revenue_cents'] is None and old['profit_cents'] is None
    assert result['totals']['profit_cents'] == 120000
    assert result['totals']['receivable_cents'] is None
    assert result['totals']['remaining_cash_cents'] is None
    assert result['datasets']['cash_events'][0]['amount_cents'] == 5000


def test_undated_cash_blocks_forecast_without_assigning_it_to_current_profit():
    source = cross_year_source()
    source['normalized']['gaps'] = [{'id': 'undated', 'code': 'undated_cash_events',
        'message': '有现金流水缺日期，保留原件待核', 'blocking': True}]
    result = calculate(source)
    assert result['totals']['profit_cents'] == 120000
    assert result['totals']['available_cents'] == 500000
    assert result['totals']['net_future_cents'] is None
    assert result['totals']['remaining_cash_cents'] is None
    assert result['datasets']['cashflow'][0]['status'] == 'incomplete'
    calc = calculation(); rows = build_extension_rows(calc, result, source)
    forecast = next(r for r in rows['calculation_06'] if r['类型'] == '现金预测')
    assert forecast['现金预测已知'] == 0
