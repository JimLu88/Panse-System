from copy import deepcopy

import pytest

from app.services import unified_finance_inventory as inventory
from app.services import unified_finance_pipeline as pipeline
from app.services.unified_finance_engine import calculate
from tests.test_unified_finance_inventory import policy
from tests.test_unified_finance_pipeline import source, run, Adapter


def snapshot():
    raw = source()
    raw['tables'] = {name: [] for name in inventory.INPUT_TABLES}
    raw['inventory_policy'] = policy()
    raw['inventory_evidence'] = {'schema': inventory.EVIDENCE_SCHEMA}
    raw['tables']['data_exceptions'] = [{'id': 1, 'status': 'open'}]
    return raw


def test_exception_status_change_cannot_change_inventory_or_financial_result():
    before = snapshot()
    after = deepcopy(before)
    after['tables']['data_exceptions'][0]['status'] = 'resolved'
    assert inventory.normalize_inventory(before) == inventory.normalize_inventory(after)
    assert pipeline.financial_freshness_identity(before) == pipeline.financial_freshness_identity(after)
    assert pipeline._financial_result_identity(calculate(before)) == pipeline._financial_result_identity(calculate(after))
    assert before['tables']['data_exceptions'][0]['status'] == 'open'


@pytest.mark.parametrize('table', inventory.INPUT_TABLES)
def test_every_inventory_input_remains_bound_including_unknown_fields(table):
    before = snapshot()
    before['tables'][table] = [{'id': 1, 'unknown_field': 'old'}]
    after = deepcopy(before)
    after['tables'][table][0]['unknown_field'] = 'changed'
    assert inventory.normalize_inventory(before)['input_hash'] != inventory.normalize_inventory(after)['input_hash']


def test_missing_table_does_not_equal_empty_table():
    before = snapshot()
    after = deepcopy(before)
    del after['tables']['part_inventory']
    assert inventory.normalize_inventory(before)['input_hash'] != inventory.normalize_inventory(after)['input_hash']


def test_status_change_during_external_readback_reaches_financial_verdict(finance_db_session, tmp_path):
    raw = snapshot()
    count = 0
    def capture():
        nonlocal count
        count += 1
        current = deepcopy(raw)
        if count > 1:
            current['tables']['data_exceptions'][0]['status'] = 'resolved'
        return current
    result = run(finance_db_session, tmp_path, capture=capture, adapter=Adapter(), run_key='status-only', publish=True)
    assert result['state'] == 'financial_blocked'  # Real inventory evidence remains incomplete.
    assert result['complete'] and not result['published']
