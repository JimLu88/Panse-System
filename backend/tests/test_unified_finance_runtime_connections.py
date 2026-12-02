"""Runtime lifecycle checks: real isolated pipeline, no external writes."""
import json

import pytest

from app.services import unified_finance_runtime as runtime
from app.services import unified_finance_notes as notes
from app.services import unified_finance_triggers as triggers
from app.services.unified_finance_checkpoint import CheckpointStore
from app.services.unified_finance_feishu import ShadowFeishu
from tests.test_unified_finance_runtime_review import runtime_env, local_adapter, run_runtime, setup_note_poll
from tests.test_unified_finance_pipeline import source


def closable(**kwargs):
    base, instances = local_adapter(**kwargs)
    class Adapter(base):
        closes = 0
        def close(self):
            self.closes += 1
    return Adapter, instances


@pytest.mark.parametrize('scenario,expected,verified', [
    ('success', 'published', True), ('gap', 'financial_blocked', True),
    ('preview', 'verified_preview', True), ('failure', 'failed', False),
    ('difference', 'verification_failed', False), ('stale', 'stale_source', False),
])
def test_every_pipeline_result_closes_once_and_only_verified_results_promote_retention(
        runtime_env, monkeypatch, scenario, expected, verified):
    state = {'gross': 10000}
    adapter, instances = closable(failure=scenario == 'failure', different=scenario == 'difference',
        effect=(lambda: state.update(gross=11000)) if scenario == 'stale' else None)
    calls = []
    def compact(self, *, verified=False):
        assert instances[0].closes == 0
        calls.append(verified)
        return {'state': 'test_compacted'}
    monkeypatch.setattr(CheckpointStore, 'compact', compact)
    if scenario == 'preview':
        run = runtime.run_daily_shadow
        def preview(*args, **kwargs):
            return {**run(*args, **kwargs), 'state': 'verified_preview'}
        monkeypatch.setattr(runtime, 'run_daily_shadow', preview)
    def capture():
        return source(gross=state['gross'], gap=scenario == 'gap')
    result = run_runtime(runtime_env, adapter, as_of='2026-12-03', capture=capture)
    assert result['state'] == expected, result
    assert calls == [verified]
    assert len(instances) == 1 and instances[0].closes == 1
    assert runtime_env.opened[0].rolled


@pytest.mark.parametrize('failure_point', ['capture', 'pipeline', 'finalize', 'pre_notes'])
def test_exceptional_exit_closes_and_does_not_compact(runtime_env, monkeypatch, failure_point):
    adapter, instances = closable()
    def fail(*args, **kwargs):
        raise RuntimeError('injected_lifecycle_failure')
    if failure_point == 'pre_notes':
        run_runtime(runtime_env, adapter, as_of='2026-12-03', capture=source)
        instances.clear()
        monkeypatch.setattr(notes, 'pull_feishu_notes', fail)
    elif failure_point == 'pipeline':
        monkeypatch.setattr(runtime, 'run_daily_shadow', fail)
    elif failure_point == 'finalize':
        monkeypatch.setattr(adapter, 'finalize_status', fail)
    monkeypatch.setattr(CheckpointStore, 'compact', lambda *args, **kwargs: pytest.fail('exception must not compact'))
    with pytest.raises(RuntimeError, match='injected_lifecycle_failure'):
        run_runtime(runtime_env, adapter, as_of='2026-12-03', capture=fail if failure_point == 'capture' else source)
    assert len(instances) == 1 and instances[0].closes == 1


@pytest.mark.parametrize('message,code', [
    ('checkpoint_shard_hash_mismatch', 'checkpoint_shard_hash_mismatch'),
    ('https://example.invalid/private-token', 'RuntimeError'),
])
def test_cleanup_failure_never_relabels_the_financial_result(runtime_env, monkeypatch, message, code):
    adapter, instances = closable()
    def fail(self, **kwargs):
        raise RuntimeError(message)
    monkeypatch.setattr(CheckpointStore, 'compact', fail)
    result = run_runtime(runtime_env, adapter, as_of='2026-12-03', capture=source)
    assert result['state'] == 'published' and result['published']
    assert result['checkpoint_cleanup'] == {'state': 'failed', 'error_code': code, 'error_type': 'RuntimeError'}
    assert instances[0].closes == 1
    saved = json.loads((runtime_env.root/'latest-run.json').read_text(encoding='utf-8'))
    assert saved == result


@pytest.mark.parametrize('failure', [False, True])
def test_poll_closes_client_before_enqueue_and_on_pull_failure(runtime_env, monkeypatch, failure):
    setup_note_poll(runtime_env, monkeypatch)
    events = []
    close = ShadowFeishu.close
    def tracked_close(self):
        events.append('closed')
        close(self)
    monkeypatch.setattr(ShadowFeishu, 'close', tracked_close)
    enqueue = triggers.mark_dirty
    def tracked_enqueue(*args, **kwargs):
        assert events == ['closed']
        events.append('enqueue')
        return enqueue(*args, **kwargs)
    monkeypatch.setattr(triggers, 'mark_dirty', tracked_enqueue)
    if failure:
        def fail(*args, **kwargs):
            raise ValueError('note_pull_failed')
        monkeypatch.setattr(notes, 'pull_feishu_notes', fail)
    result = runtime.poll_feishu_notes_job()
    assert result['state'] == ('failed' if failure else 'queued'), result
    assert events == (['closed'] if failure else ['closed', 'enqueue'])
