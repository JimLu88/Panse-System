"""Stage-time month evidence binding and inventory freshness, no external IO."""
import copy
from pathlib import Path

import pytest

from app.services import unified_finance_pipeline as pipeline
from app.services import unified_finance_period_control as pc
from app.services import unified_finance_store as store
from tests.test_unified_finance_pipeline import Adapter, run, source
from tests.test_unified_finance_period_control import ACCOUNT, MONTH, cash_rows, check


def control_source():
    raw = source()
    raw['normalized']['cash_events'] = [pc._cash_projection(r, ACCOUNT) for r in cash_rows()]
    raw['normalized']['accounts'] = [{'id': 'account:' + ACCOUNT}]
    raw['account_control_evidence'] = {'controls': [check()], 'expected_accounts': [ACCOUNT]}
    raw['months'] = ['2026-01', '2026-12']
    return raw


def test_account_controls_saved_against_staged_cash_before_remote_prepare(finance_db_session, tmp_path):
    db = finance_db_session
    receipt = run(db, tmp_path, capture=control_source, run_key='controls')
    assert receipt['state'] == 'preview_ready', receipt
    result = pc.list_account_controls(db, receipt['batch_id'])
    by_month = {r['month']: r for r in result['months']}
    assert by_month[MONTH]['ok']
    assert not by_month['2026-12']['ok']
    assert by_month['2026-12']['issues'] == ['missing_account_control:' + ACCOUNT]
    january = by_month[MONTH]
    assert january['controls'][ACCOUNT]['cash_digest'] == check()['cash_digest']
    assert january['cash_row_set']
    assert store.control(db, f"period-proof:{receipt['batch_id']}:{MONTH}:" + january['receipt_hash'])


def test_incomplete_original_statement_is_saved_as_blocked_not_zero(finance_db_session, tmp_path):
    raw = control_source()
    raw['account_control_evidence']['controls'] = [check(docs=[])]
    receipt = run(finance_db_session, tmp_path, capture=lambda: raw, run_key='missing-original')
    assert receipt['state'] == 'preview_ready', receipt
    result = pc.list_account_controls(finance_db_session, receipt['batch_id'])
    january = next(r for r in result['months'] if r['month'] == MONTH)
    assert not january['ok']
    assert january['controls'][ACCOUNT]['source_controls'].get('opening_cents') is None
    assert january['controls'][ACCOUNT]['erp_controls']['expense_cents'] == 300


@pytest.mark.parametrize('change,code', [
    ('cash', 'account_control_not_bound_to_batch_cash'),
    ('scope', 'account_scope_incomplete'),
    ('hash', 'account_control_changed'),
])
def test_bad_control_identity_blocks_before_any_external_write(finance_db_session, tmp_path, change, code):
    raw = control_source()
    if change == 'cash': raw['normalized']['cash_events'][0]['amount_cents'] += 1
    elif change == 'scope': raw['account_control_evidence']['expected_accounts'] = []
    else: raw['account_control_evidence']['controls'][0]['cash_digest'] = 'tampered'
    adapter = Adapter()
    receipt = run(finance_db_session, tmp_path, capture=lambda: raw, adapter=adapter, run_key='bad-controls')
    assert receipt['state'] == 'failed' and receipt['error_code'] == code, receipt
    assert adapter.preparations == adapter.executions == 0


def test_inventory_previous_is_financial_freshness_but_not_business_input():
    raw = source(); changed = copy.deepcopy(raw)
    changed['inventory_previous'] = {'value': 'prior result'}
    assert pipeline.inventory_business_identity(raw) == pipeline.inventory_business_identity(changed)
    assert pipeline.financial_freshness_identity(raw) != pipeline.financial_freshness_identity(changed)


def test_changed_inventory_basis_during_external_check_never_publishes(finance_db_session, tmp_path):
    captures = []
    def capture():
        raw = source()
        captures.append(True)
        raw['inventory_previous'] = {'marker': len(captures)}
        return raw
    receipt = run(finance_db_session, tmp_path, capture=capture, adapter=Adapter(), run_key='changed-basis', publish=True)
    assert receipt['state'] == 'stale_source'
    assert not store.control(finance_db_session, 'publication').payload


def test_bridge_and_every_current_unified_service_participates_in_implementation_hash():
    root = Path(pipeline.__file__).parent
    current = {p.name for p in root.glob('unified_finance_*.py')}
    assert current <= set(pipeline.IMPLEMENTATION_FILES)
    assert 'unified_finance_inventory_bridge.py' in pipeline.IMPLEMENTATION_FILES
