"""Runtime uses committed workspace manifests without touching legacy backups."""
import json

import pytest

from app.services import unified_finance_runtime as runtime
from app.services import unified_finance_notes as notes
from app.services.unified_finance_checkpoint import CheckpointStore, RECEIPT_SCHEMA
from tests.test_unified_finance_runtime_review import runtime_env, local_adapter, run_runtime, setup_note_poll
from tests.test_unified_finance_pipeline import source


def test_runtime_resumes_manifest_without_legacy_file_and_poll_reads_current_batch(runtime_env, monkeypatch):
    env = runtime_env
    adapter, instances = local_adapter()
    first = run_runtime(env, adapter, as_of='2026-12-03', capture=source)
    assert first['state'] == 'published', first
    checkpoint = CheckpointStore(env.root / 'bootstrap.json')
    assert checkpoint.manifest_path.is_file()
    assert checkpoint.load()['last_result_batch_id'] == first['batch_id']
    # Temp test fixture only; production legacy backup is retained.
    checkpoint.legacy_path.unlink()
    again = run_runtime(env, adapter, as_of='2026-12-03', capture=source)
    assert again['batch_id'] == first['batch_id']
    assert sum(a.executions for a in instances) == 1
    calls = []
    monkeypatch.setattr(notes, 'pull_feishu_notes', lambda db, client, **kwargs: calls.append(kwargs['batch_id']) or {'state': 'unchanged'})
    prior = checkpoint.manifest_path.read_bytes()
    result = runtime.poll_feishu_notes_job()
    assert result['state'] == 'unchanged', result
    assert calls == [first['batch_id']]
    assert checkpoint.manifest_path.read_bytes() == prior


def test_note_poll_loads_legacy_readonly_without_migrating_it(runtime_env, monkeypatch):
    env = runtime_env
    setup_note_poll(env, monkeypatch)
    checkpoint = CheckpointStore(env.root / 'bootstrap.json')
    before = checkpoint.legacy_path.read_bytes()
    result = runtime.poll_feishu_notes_job()
    assert result['state'] == 'queued' and result['notes']['imported'] == 1, result
    assert not checkpoint.manifest_path.exists()
    assert checkpoint.legacy_path.read_bytes() == before


def test_corrupt_manifest_never_falls_back_to_valid_legacy_before_credentials(runtime_env):
    env = runtime_env
    checkpoint = CheckpointStore(env.root / 'bootstrap.json')
    workspace = checkpoint.load()
    checkpoint.save(workspace)
    checkpoint.manifest_path.write_text('{}', encoding='utf-8')
    adapter, _ = local_adapter()
    with pytest.raises(ValueError, match='checkpoint_manifest_invalid'):
        run_runtime(env, adapter, as_of='2026-12-03', capture=source)
    assert not env.opened


def test_runtime_forwards_dirty_table_and_returns_partition_receipt_on_same_workspace(runtime_env):
    env = runtime_env
    adapter, _ = local_adapter()
    receipts = []
    class PartitionAdapter(adapter):
        def __init__(self, credentials, **kwargs):
            super().__init__(credentials, **kwargs)
            assert kwargs['partitioned_checkpoint'] is True
            self.persist = kwargs['persist_state']
        def prepare(self, **kwargs):
            self.state.setdefault('rolling', {})['calculation_01'] = {'pending': {'state': 'unknown', 'ids': ['one']}}
            receipts.append(self.persist(self.state, dirty_table='calculation_01'))
            self.state['rolling']['calculation_01'] = {'pending': None, 'owned': {'one': 'record-one'}}
            receipts.append(self.persist(self.state, dirty_table='calculation_01'))
            return super().prepare(**kwargs)
    result = run_runtime(env, PartitionAdapter, as_of='2026-12-03', capture=source)
    assert result['state'] == 'published', result
    assert all(r['schema'] == RECEIPT_SCHEMA and r['workspace_state_hash'] for r in receipts)
    assert receipts[1]['revision'] > receipts[0]['revision']
    state = CheckpointStore(env.root / 'bootstrap.json').load()
    assert state['rolling']['calculation_01'] == {'pending': None, 'owned': {'one': 'record-one'}}
