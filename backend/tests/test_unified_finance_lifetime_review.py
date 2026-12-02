"""Independent ownership/lifetime checks without external services or large data."""
import gc
import weakref

import pytest

from app.services import unified_finance_pipeline as pipeline
from app.services import unified_finance_store as store
from app.services.unified_finance_adapter import UnifiedFinanceFeishuAdapter
from tests.test_unified_finance_pipeline import Adapter, source
from tests.test_unified_finance_prepare import planned


class TrackedDict(dict):
    pass


class TrackedList(list):
    pass


@pytest.mark.parametrize('mode,expected', [
    ('unchanged', 'published'), ('source_changed', 'stale_source'),
    ('refresh_failed', 'failed'), ('financial_blocked', 'financial_blocked'),
])
def test_daily_releases_first_raw_and_result_before_independent_refresh(
        finance_db_session, tmp_path, monkeypatch, mode, expected):
    raw_refs, result_refs, calls = [], [], []
    original_calculate = pipeline.calculate

    def calculate(value):
        result = TrackedDict(original_calculate(value))
        result_refs.append(weakref.ref(result))
        return result

    def capture():
        if calls:
            gc.collect()
            assert raw_refs[0]() is None, 'daily closure retained first raw snapshot'
            assert result_refs[0]() is None, 'original financial result survived into fresh capture'
            if mode == 'refresh_failed':
                raise RuntimeError('synthetic_fresh_capture_failed')
        calls.append(True)
        value = TrackedDict(source(gross=10001 if len(calls) > 1 and mode == 'source_changed' else 10000,
                                  gap=mode == 'financial_blocked'))
        raw_refs.append(weakref.ref(value))
        return value

    monkeypatch.setattr(pipeline, 'calculate', calculate)
    receipt = pipeline.run_daily_shadow(finance_db_session, capture=capture, adapter=Adapter(),
        as_of='2026-12-03', publish=True, lock_path=tmp_path/'lifetime.lock')
    assert receipt['state'] == expected, receipt
    pointer = store.control(finance_db_session, 'publication').payload
    if expected == 'published':
        assert pointer['batch_id'] == receipt['batch_id']
    else:
        assert pointer == {}
    if mode == 'refresh_failed':
        assert receipt['error_code'] == 'synthetic_fresh_capture_failed'
    else:
        assert len(calls) == 2
    # The archived store is intact although the former top-level Python graphs
    # were released. No assertion claims that every allocator page was freed.
    from app.models.unified_finance import UnifiedFinanceRow
    from sqlalchemy import select
    saved = finance_db_session.scalars(select(UnifiedFinanceRow).where(
        UnifiedFinanceRow.batch_id == receipt['batch_id'], UnifiedFinanceRow.table_key == 'input_orders')).all()
    assert len(saved) == 1 and saved[0].payload['gross_cents'] == 10000


def test_fresh_recomputation_is_compared_to_saved_original_digest(finance_db_session, tmp_path, monkeypatch):
    original_calculate = pipeline.calculate
    calls = []

    def changed_calculation(value):
        calls.append(True)
        result = original_calculate(value)
        if len(calls) == 2:
            result['totals']['synthetic_changed_value'] = 1
        return result

    monkeypatch.setattr(pipeline, 'calculate', changed_calculation)
    receipt = pipeline.run_shadow(finance_db_session, capture=source, adapter=Adapter(),
        run_key='lifetime-fresh-result', publish=True, lock_path=tmp_path/'lifetime.lock')
    assert len(calls) == 2
    assert receipt['state'] == 'stale_formula'
    assert receipt['error_code'] == 'formula_changed_before_publication'
    assert store.control(finance_db_session, 'publication').payload == {}


def test_adapter_releases_verified_readbacks_keeps_client_and_both_finalizers_work():
    client, adapter, snapshot, result, batch, plan = planned()
    calc = plan['calc']
    del plan
    readback_refs, verification_refs, checks, bindings = [], [], [], []
    original_readback = adapter._readback

    def readback(*args):
        value = TrackedList(original_readback(*args))
        readback_refs.append(weakref.ref(value))
        return value

    def verify(*args, **kwargs):
        gc.collect()
        assert all(ref() is None for ref in readback_refs)
        assert all(ref() is None for ref in verification_refs)
        checks.append(True)
        value = TrackedDict(state='passed', checked_fields=19, difference_count=0,
                            observed={'synthetic': [1, 2, 3]})
        verification_refs.append(weakref.ref(value))
        return value

    def bind(value):
        gc.collect()
        assert all(ref() is None for ref in readback_refs)
        assert all(ref() is None for ref in verification_refs)
        bindings.append(value)

    adapter._readback = readback
    adapter.binding_callback = bind
    calc.verify = verify
    evidence = adapter.execute(snapshot=snapshot, result=result, batch=batch, state={}, checkpoint=lambda state: None)
    assert evidence['state'] == 'passed' and evidence['checked_fields'] == 19
    assert len(checks) == 2 and not bindings
    assert not {'inputs','sealed','snapshot','result'} & set(adapter._plans[batch.id])
    assert adapter._plans[batch.id]['calc'].client is client
    candidate=client.state['verified_navigation_candidate']
    receipt = {'batch_id': batch.id, 'state': 'verified_preview', 'cutoff': '2026-12-03',
               'external_contract':candidate['contract'],'verification':evidence}
    assert adapter.finalize_verified_navigation(receipt)['state']=='verified'
    assert bindings
    assert adapter.finalize_cases(receipt, [])['table_id'] == 'control_06'
    assert adapter.finalize_status(receipt)['table_id'] == 'control_04'


@pytest.mark.parametrize('failure_phase', [1, 2])
def test_failed_formula_verification_retains_exact_details_and_does_not_compact(failure_phase):
    client, adapter, snapshot, result, batch, plan = planned()
    calls = []
    failed = {'state': 'failed', 'difference_count': 1,
              'differences': [{'table': 'calculation_01', 'id': 'synthetic', 'expected': 101, 'observed': 100}],
              'formula_hash': 'synthetic-formula-hash'}

    def verify(*args, **kwargs):
        calls.append(True)
        return failed if len(calls) == failure_phase else {'state': 'passed', 'checked_fields': 1, 'difference_count': 0}

    plan['calc'].verify = verify
    adapter.binding_callback = lambda value: pytest.fail('failed verification cannot publish bindings')
    actual = adapter.execute(snapshot=snapshot, result=result, batch=batch, state={}, checkpoint=lambda state: None)
    assert actual is failed and actual['differences'][0]['observed'] == 100
    assert adapter._plans[batch.id] is plan and 'inputs' in plan and 'sealed' in plan


def test_close_clears_retained_plans_even_if_one_client_close_fails():
    adapter = UnifiedFinanceFeishuAdapter(None)
    calls = []

    class Client:
        def __init__(self, fail):
            self.fail = fail

        def close(self):
            calls.append(self.fail)
            if self.fail:
                raise RuntimeError('synthetic_close_failed')

    adapter._clients = [Client(True), Client(False)]
    adapter._plans[1] = {'inputs': {'x': [1]}, 'sealed': {'y': [2]}}
    with pytest.raises(RuntimeError, match='synthetic_close_failed'):
        adapter.close()
    assert calls == [True, False] and not adapter._plans and not adapter._clients
    adapter.close()
    assert calls == [True, False]
    with pytest.raises(RuntimeError, match='unified_finance_adapter_closed'):
        adapter.client({}, lambda state: None)
