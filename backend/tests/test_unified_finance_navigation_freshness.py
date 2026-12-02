"""Pipeline freshness gates real rolling navigation; remote formulas are fake."""
from copy import deepcopy
import gzip
import json

import pytest

from app.services.unified_finance_adapter import UnifiedFinanceFeishuAdapter
from app.services.unified_finance_checkpoint import CheckpointStore
from app.services.unified_finance_pipeline import run_shadow
from app.services import unified_finance_store as store
from tests.test_unified_finance_sharded_adapter import MemoryRollingFeishu, source_for, forced_partitions


class PipelineRollingAdapter(UnifiedFinanceFeishuAdapter):
    def __init__(self, client, source, callback, archive_root, *, mutate_after=False):
        super().__init__(None, binding_callback=callback, archive_root=archive_root)
        self.memory_client = client
        self.mutable_source = source
        self.mutate_after = mutate_after

    def client(self, state, checkpoint):
        return self.memory_client

    def execute(self, **kwargs):
        batch = kwargs['batch']
        self.memory_client.install_fake_formula_results(self._plans[batch.id])
        self.memory_client.remote.archived_batches.add(batch.id)
        receipt = super().execute(**kwargs)
        if self.mutate_after:
            self.mutable_source['source_version'] = 'changed-after-external-verification'
            self.mutable_source['normalized']['orders'][0]['gross_cents'] += 1
        return receipt


def run_candidate(db, tmp_path, monkeypatch, *, mutate_after=False):
    forced_partitions(monkeypatch, {'expenses': 2})
    client = MemoryRollingFeishu(); source = source_for(); callbacks = []
    adapter = PipelineRollingAdapter(client, source, lambda value: callbacks.append(deepcopy(value)),
                                     tmp_path, mutate_after=mutate_after)
    receipt = run_shadow(db, capture=lambda: deepcopy(source), adapter=adapter,
        run_key='navigation-freshness', publish=True, lock_path=tmp_path/'pipeline.lock')
    return client, source, callbacks, adapter, receipt


def active_batches(client):
    return {key: value.get('active', {}).get('batch_id')
            for key, value in client.state.get('partition_navigation_v1', {}).items()}


def test_real_pipeline_stale_source_does_not_activate_navigation_or_callback(finance_db_session, tmp_path, monkeypatch):
    client, _, callbacks, adapter, receipt = run_candidate(finance_db_session, tmp_path, monkeypatch, mutate_after=True)
    assert receipt['state'] == 'stale_source' and not receipt['published']
    assert not callbacks and not any(active_batches(client).values())
    assert store.control(finance_db_session, 'publication').payload == {}
    before = deepcopy(client.remote.calls)
    assert adapter.finalize_verified_navigation(receipt)['state'] == 'not_eligible'
    assert client.remote.calls == before and not callbacks
    # Durable external candidate may be inspected/recovered, but cannot be
    # mistaken for a source-verified publication just because execute passed.
    assert client.state['verified_navigation_candidate']['verification']['state'] == 'passed'


def test_terminal_restart_recovers_small_candidate_and_exact_archives(finance_db_session, tmp_path, monkeypatch):
    client, source, callbacks, adapter, receipt = run_candidate(finance_db_session, tmp_path, monkeypatch)
    assert receipt['state'] == 'financial_blocked' and receipt['complete']
    assert not callbacks and not any(active_batches(client).values())
    assert set(adapter._plans[receipt['batch_id']]) == {'calc', 'navigation_candidate'}
    assert not {'inputs', 'expected', 'sealed'} & set(client.state['verified_navigation_candidate'])
    legacy = tmp_path/'workspace.json'
    legacy.write_text(json.dumps(client.state, ensure_ascii=False), encoding='utf-8')
    checkpoint = CheckpointStore(legacy); state = checkpoint.load(); checkpoint.save(state)
    restarted = MemoryRollingFeishu(CheckpointStore(legacy).load(), client.remote)
    finalizer = PipelineRollingAdapter(restarted, source, lambda value: callbacks.append(deepcopy(value)), tmp_path)
    assert not finalizer._plans
    result = finalizer.finalize_verified_navigation(receipt)
    assert result['state'] == 'verified' and result['atomic_across_views'] is False
    assert len(callbacks) == 1 and active_batches(restarted)['partition_directory:expenses'] == receipt['batch_id']
    patches = sum(count for (method, _), count in restarted.remote.calls.items() if method == 'PATCH')
    finalizer.finalize_verified_navigation(receipt)
    assert sum(count for (method, _), count in restarted.remote.calls.items() if method == 'PATCH') == patches


def test_candidate_hash_damage_prevents_all_promotion(finance_db_session, tmp_path, monkeypatch):
    client, _, callbacks, adapter, receipt = run_candidate(finance_db_session, tmp_path, monkeypatch)
    client.state['verified_navigation_candidate']['bindings']['expenses']['table_id'] = 'tampered'
    before = deepcopy(client.remote.calls)
    with pytest.raises(ValueError, match='verified_navigation_candidate_changed'):
        adapter.finalize_verified_navigation(receipt)
    assert not callbacks and not any(active_batches(client).values()) and client.remote.calls == before


@pytest.mark.parametrize('changed', ['contract', 'verification', 'batch'])
def test_mismatched_terminal_receipt_cannot_promote(finance_db_session, tmp_path, monkeypatch, changed):
    client, _, callbacks, adapter, receipt = run_candidate(finance_db_session, tmp_path, monkeypatch)
    altered = deepcopy(receipt)
    if changed == 'contract':
        altered['external_contract']['sealed_set_hash'] = 'wrong'
    elif changed == 'verification':
        altered['verification']['source_hash'] = 'wrong'
    else:
        altered['batch_id'] += 1
    with pytest.raises(ValueError, match='verified_navigation_'):
        adapter.finalize_verified_navigation(altered)
    assert not callbacks and not any(active_batches(client).values())


@pytest.mark.parametrize('damage', ['archive', 'verification_file', 'missing_archive'])
def test_archive_damage_keeps_navigation_unpromoted(finance_db_session, tmp_path, monkeypatch, damage):
    client, _, callbacks, adapter, receipt = run_candidate(finance_db_session, tmp_path, monkeypatch)
    batch = receipt['batch_id']; archive = tmp_path/'archives'/f'{batch}.json.gz'
    if damage == 'archive':
        with gzip.open(archive, 'wt', encoding='utf-8') as stream:
            json.dump({'tampered': True}, stream, sort_keys=True)
    elif damage == 'missing_archive':
        archive.unlink()
    else:
        path = tmp_path/'archives'/f'{batch}.verification.json'
        content = json.loads(path.read_text(encoding='utf-8')); content['table_count'] += 1
        path.write_text(json.dumps(content), encoding='utf-8')
    with pytest.raises(ValueError, match='verified_navigation_|invalid_finance_archive'):
        adapter.finalize_verified_navigation(receipt)
    assert not callbacks and not any(active_batches(client).values())
