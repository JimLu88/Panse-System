"""Runtime carry-forward counterexamples, isolated SQLite and no remote IO."""
import copy

import pytest
from sqlalchemy import select

from app.models.unified_finance import UnifiedFinanceBatch, UnifiedFinanceRow
from app.services import unified_finance_runtime as runtime
from app.services import unified_finance_pipeline as pipeline
from app.services import unified_finance_inventory as inventory
from app.services import unified_finance_store as store
from tests.test_unified_finance_runtime_review import runtime_env, local_adapter, run_runtime
from tests.test_unified_finance_pipeline import source
from tests.test_unified_finance_inventory import facts, event, purchase, policy


def inventory_source(gross=10000):
    raw = source(gross=gross)
    raw['inventory_policy'] = policy()
    raw['inventory_evidence'] = {'schema': inventory.EVIDENCE_SCHEMA}
    return raw


@pytest.fixture
def simple_inventory(monkeypatch):
    def normalize(snapshot):
        amount = snapshot['normalized']['orders'][0]['gross_cents']
        return facts(event('r1', 'receipt', 10, '2026-01-02', purchase_id='p1'),
            purchases=[purchase(amount=amount)])
    monkeypatch.setattr(inventory, 'normalize_inventory', normalize)


def test_unchanged_reruns_reuse_saved_basis_and_changed_business_uses_prior_result(runtime_env, simple_inventory):
    env = runtime_env
    adapter, instances = local_adapter()
    first = run_runtime(env, adapter, as_of='2026-12-03', capture=inventory_source)
    assert first['state'] == 'published', first
    again = run_runtime(env, adapter, as_of='2026-12-03', capture=inventory_source)
    third = run_runtime(env, adapter, as_of='2026-12-03', capture=inventory_source)
    assert first['batch_id'] == again['batch_id'] == third['batch_id']
    assert sum(a.executions for a in instances) == 1
    with env.sessions() as db:
        prior = runtime.previous_inventory_context(db)
        assert prior['baseline']['inventory_previous'] is None
        original_state = prior['state']
    changed = run_runtime(env, adapter, as_of='2026-12-03', capture=lambda: inventory_source(11000))
    assert changed['state'] == 'published' and changed['batch_id'] != first['batch_id'], changed
    for _ in range(3):
        assert run_runtime(env, adapter, as_of='2026-12-03', capture=lambda: inventory_source(11000))['batch_id'] == changed['batch_id']
    assert sum(a.executions for a in instances) == 2
    with env.sessions() as db:
        latest = runtime.previous_inventory_context(db)
        assert latest['baseline']['inventory_previous'] == original_state
        assert latest['state']['cost_adjustments'][0]['adjustment_cents'] == 1000


@pytest.mark.parametrize('change', ['implementation', 'notes'])
def test_changed_implementation_or_notes_cannot_reuse_previous_input_basis(runtime_env, simple_inventory, monkeypatch, change):
    env = runtime_env
    adapter, _ = local_adapter()
    first = run_runtime(env, adapter, as_of='2026-12-03', capture=inventory_source)
    with env.sessions() as db:
        old = runtime.previous_inventory_context(db)['state']
        if change == 'notes':
            store.add_note(db, table_key='orders', row_id='o1', note='人工复核说明', expected_revision=0, author='test')
            db.commit()
    if change == 'implementation':
        monkeypatch.setattr(runtime, 'implementation_fingerprint', lambda: 'new-implementation')
        monkeypatch.setattr(pipeline, 'implementation_fingerprint', lambda: 'new-implementation')
    changed = run_runtime(env, adapter, as_of='2026-12-03', capture=inventory_source)
    assert changed['batch_id'] != first['batch_id']
    with env.sessions() as db:
        assert runtime.previous_inventory_context(db)['baseline']['inventory_previous'] == old
    assert run_runtime(env, adapter, as_of='2026-12-03', capture=inventory_source)['batch_id'] == changed['batch_id']


def test_unverified_newer_result_is_not_a_predecessor(runtime_env, simple_inventory):
    env = runtime_env
    adapter, _ = local_adapter()
    first = run_runtime(env, adapter, as_of='2026-12-03', capture=inventory_source)
    bad_adapter, _ = local_adapter(different=True)
    failed = run_runtime(env, bad_adapter, as_of='2026-12-03', capture=lambda: inventory_source(99999))
    assert failed['state'] == 'verification_failed'
    with env.sessions() as db:
        assert runtime.previous_inventory_context(db)['batch_id'] == first['batch_id']


def test_externally_verified_blocked_result_keeps_known_state_and_stable_rerun(runtime_env, simple_inventory):
    env = runtime_env
    adapter, instances = local_adapter()
    def capture():
        raw = inventory_source()
        raw['normalized']['gaps'] = [{'id': 'real-missing-proof', 'message': '凭据仍待核实'}]
        return raw
    first = run_runtime(env, adapter, as_of='2026-12-03', capture=capture)
    assert first['state'] == 'financial_blocked' and first['blocking_count'] > 0
    with env.sessions() as db:
        assert runtime.previous_inventory_context(db)['batch_id'] == first['batch_id']
    assert run_runtime(env, adapter, as_of='2026-12-03', capture=capture)['batch_id'] == first['batch_id']
    # A blocked preview may be reverified, but its baseline never makes new batches.
    assert all(a.executions <= 1 for a in instances)


@pytest.mark.parametrize('part', ['state', 'rowset', 'baseline'])
def test_tampered_previous_evidence_is_rejected(runtime_env, simple_inventory, part):
    env = runtime_env
    adapter, _ = local_adapter()
    first = run_runtime(env, adapter, as_of='2026-12-03', capture=inventory_source)
    with env.sessions() as db:
        if part == 'state':
            row = db.scalar(select(UnifiedFinanceRow).where(UnifiedFinanceRow.batch_id == first['batch_id'],
                UnifiedFinanceRow.table_key == 'inventory_state'))
            row.payload = {**row.payload, 'value': {}}
        elif part == 'rowset':
            batch = db.get(UnifiedFinanceBatch, first['batch_id'])
            batch.result_hash = 'wrong'
        else:
            row = store.control(db, f"inventory-baseline:{first['batch_id']}")
            row.payload = {**row.payload, 'inventory_previous': {'changed': True}}
        db.commit()
        with pytest.raises(ValueError, match='previous_inventory'):
            runtime.previous_inventory_context(db)


def test_first_and_final_capture_keep_same_basis_even_if_newer_result_appears(runtime_env, simple_inventory, monkeypatch):
    env = runtime_env
    adapter, _ = local_adapter()
    run_runtime(env, adapter, as_of='2026-12-03', capture=inventory_source)
    with env.sessions() as db:
        previous = runtime.previous_inventory_context(db)['state']
    snapshots = []
    def run(db, *, capture, **kwargs):
        snapshots.append(capture())
        # Simulate a later changed pointer. No real publication is performed.
        monkeypatch.setattr(runtime, 'previous_inventory_context', lambda db: pytest.fail('must not reselect basis'))
        snapshots[0]['inventory_previous']['formula_rows'][0]['cost_cents'] = -1
        snapshots.append(capture())
        return {'state': 'captured'}
    monkeypatch.setattr(runtime, 'run_daily_shadow', run)
    result = run_runtime(env, adapter, as_of='2026-12-03', capture=lambda: inventory_source(11000))
    assert result['state'] == 'captured'
    assert snapshots[1]['inventory_previous'] == previous


def test_old_verified_batch_without_baseline_migrates_once_using_stored_result(runtime_env, simple_inventory):
    env = runtime_env
    adapter, instances = local_adapter()
    first = run_runtime(env, adapter, as_of='2026-12-03', capture=inventory_source)
    with env.sessions() as db:
        previous = runtime.previous_inventory_context(db)['state']
        db.delete(store.control(db, f"inventory-baseline:{first['batch_id']}")); db.commit()
    migrated = run_runtime(env, adapter, as_of='2026-12-03', capture=inventory_source)
    assert migrated['batch_id'] != first['batch_id']
    with env.sessions() as db:
        assert runtime.previous_inventory_context(db)['baseline']['inventory_previous'] == previous
    assert run_runtime(env, adapter, as_of='2026-12-03', capture=inventory_source)['batch_id'] == migrated['batch_id']
    assert sum(a.executions for a in instances) == 2
