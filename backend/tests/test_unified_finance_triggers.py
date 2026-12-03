"""Event/queue verification in isolated stores; no real financial source or Feishu."""
from concurrent.futures import ThreadPoolExecutor
import json
import sqlite3

import pytest
from sqlalchemy import Integer, String, create_engine, delete, event, insert, select, update
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker

from app.models.unified_finance import ShadowFinanceBase, UnifiedFinanceControl, UnifiedFinanceNote
from app.services import unified_finance_triggers as triggers
from app.services import unified_finance_runtime as runtime


class SourceBase(DeclarativeBase):
    pass


class Order(SourceBase):
    __tablename__ = 'orders'
    id: Mapped[int] = mapped_column(primary_key=True)
    amount: Mapped[int] = mapped_column(Integer, default=0)


class Setting(SourceBase):
    __tablename__ = 'system_settings'
    id: Mapped[int] = mapped_column(primary_key=True)
    key: Mapped[str] = mapped_column(String(128))
    value_plain: Mapped[str] = mapped_column(String(128), default='0')


class Accessory(SourceBase):
    __tablename__ = 'order_accessory_items'
    id: Mapped[int] = mapped_column(primary_key=True)
    qty_required: Mapped[int] = mapped_column(default=1)
    alert_reason: Mapped[str] = mapped_column(default='old')
    alert_level: Mapped[str] = mapped_column(default='low')
    updated_at: Mapped[str] = mapped_column(default='before', onupdate='after')


@pytest.fixture()
def observed(tmp_path, monkeypatch):
    root = tmp_path / 'state'
    monkeypatch.setattr(triggers, 'state_directory', lambda: root)
    monkeypatch.setattr(triggers, '_last_enqueue_error', None)
    triggers.install_listeners()
    engine = create_engine('sqlite:///' + (tmp_path / 'business.sqlite').as_posix())
    SourceBase.metadata.create_all(engine)
    ShadowFinanceBase.metadata.create_all(engine)
    yield root, engine
    for name, callback in triggers._LISTENERS:
        if event.contains(Session, name, callback):
            event.remove(Session, name, callback)
    engine.dispose()


def activate(root):
    root.mkdir(parents=True, exist_ok=True)
    (root / 'activation.json').write_text(json.dumps({'tenant': 'panse', 'mode': 'shadow',
        'legacy_switch': False, 'enabled': True}), encoding='utf-8')


def queued(root, monkeypatch, at=1000):
    monkeypatch.setattr(triggers.time, 'time', lambda: at)
    return triggers.mark_dirty('orders', root)


def test_empty_status_is_read_only(tmp_path):
    root = tmp_path / 'absent'
    assert not triggers.status(root)['pending']
    assert not root.exists()


def test_accessory_reminder_orm_and_dml_do_not_enqueue_but_business_changes_do(observed):
    root, engine = observed
    with Session(engine) as db:
        obj = Accessory(id=1)
        db.add(obj); db.commit()
        assert triggers.status(root)['revision'] == 1
        obj.alert_reason = 'daily refreshed'; obj.alert_level = 'high'; db.commit()
        assert triggers.status(root)['revision'] == 1
        db.execute(update(Accessory).where(Accessory.id == 1).values(alert_reason='next'))
        db.commit()
        assert triggers.status(root)['revision'] == 1
        assert db.get(Accessory, 1).updated_at == 'after'
        obj.qty_required = 2; obj.alert_reason = 'quantity changed'; db.commit()
        assert triggers.status(root)['revision'] == 2
        db.execute(update(Accessory).where(Accessory.id == 1).values(qty_required=3, alert_level='low'))
        db.commit()
        assert triggers.status(root)['revision'] == 3
        db.delete(obj); db.commit()
        assert triggers.status(root)['revision'] == 4


def test_accessory_bulk_parameter_update_is_conservatively_observed(observed):
    root, engine = observed
    with Session(engine) as db:
        db.add(Accessory(id=1)); db.commit()
        db.execute(update(Accessory), [{'id': 1, 'qty_required': 4}]); db.commit()
        assert triggers.status(root)['revision'] == 2


def test_accessory_reminder_rollback_does_not_hide_later_business_commit(observed):
    root, engine = observed
    with Session(engine) as db:
        db.add(Accessory(id=1)); db.commit()
        obj = db.get(Accessory, 1)
        obj.alert_reason = 'rollback'; db.flush(); db.rollback()
        obj.qty_required = 9; db.commit()
        assert triggers.status(root)['revision'] == 2


def test_many_flushes_emit_once_only_after_root_commit(observed):
    root, engine = observed
    triggers.install_listeners()  # registration is idempotent
    with Session(engine) as db:
        for number in range(5):
            db.add(Order(id=number, amount=number))
            db.flush()
        assert not triggers.status(root)['pending']
        db.commit()
    state = triggers.status(root)
    assert state['revision'] == 1 and state['reasons'] == ['orders']


def test_rollback_does_not_enqueue_and_session_can_be_reused(observed):
    root, engine = observed
    with Session(engine) as db:
        db.add(Order(id=1)); db.flush(); db.rollback()
        assert not triggers.status(root)['pending']
        db.add(Order(id=2)); db.commit()
        assert triggers.status(root)['revision'] == 1


def test_nested_commit_waits_for_outer_commit_and_outer_rollback_cancels(observed):
    root, engine = observed
    with Session(engine) as db:
        with db.begin_nested():
            db.add(Order(id=1)); db.flush()
        assert not triggers.status(root)['pending']
        db.rollback()
        assert not triggers.status(root)['pending']


def test_nested_rollback_does_not_discard_outer_changes(observed):
    root, engine = observed
    with Session(engine) as db:
        db.add(Order(id=1)); db.flush()
        nested = db.begin_nested()
        db.add(Order(id=2)); db.flush(); nested.rollback()
        db.commit()
    assert triggers.status(root)['revision'] == 1


def test_nested_only_rollback_leaves_no_trigger(observed):
    root, engine = observed
    with Session(engine) as db:
        nested = db.begin_nested()
        db.add(Order(id=1)); db.flush(); nested.rollback()
        db.commit()
    assert not triggers.status(root)['pending']


def test_only_financial_settings_and_key_renames_are_observed(observed):
    root, engine = observed
    with Session(engine) as db:
        obj = Setting(id=1, key='unrelated_setting', value_plain='1')
        db.add(obj); db.commit()
        assert not triggers.status(root)['pending']
        obj.key = 'fin_tax_rate'; db.commit()
        assert triggers.status(root)['revision'] == 1
        obj.key = 'unrelated_setting'; db.commit()
        assert triggers.status(root)['revision'] == 2


def test_orm_dml_update_delete_and_setting_key_scope(observed):
    root, engine = observed
    with Session(engine) as db:
        db.execute(Order.__table__.insert(), [{'id': 1, 'amount': 4}]); db.commit()
        assert triggers.status(root)['revision'] == 1
        db.execute(update(Order).where(Order.id == 1).values(amount=5)); db.commit()
        assert triggers.status(root)['revision'] == 2
        db.execute(delete(Order).where(Order.id == 1)); db.rollback()
        assert triggers.status(root)['revision'] == 2
        db.add_all([Setting(id=1, key='other'), Setting(id=2, key='fin_tax_rate')]); db.commit()
        assert triggers.status(root)['revision'] == 3
        db.execute(update(Setting).where(Setting.key == 'other').values(value_plain='8')); db.commit()
        assert triggers.status(root)['revision'] == 3
        db.execute(update(Setting).where(Setting.key == 'fin_tax_rate').values(value_plain='9')); db.commit()
        assert triggers.status(root)['revision'] == 4
        db.execute(delete(Setting).where(Setting.key == 'fin_tax_rate')); db.commit()
        assert triggers.status(root)['revision'] == 5


def test_erp_notes_trigger_but_feishu_pull_and_shadow_outputs_do_not(observed):
    root, engine = observed
    with Session(engine) as db:
        db.add(UnifiedFinanceNote(table_key='components', row_id='1', revision=1,
            note='合成测试', origin='feishu', author='tester'))
        db.add(UnifiedFinanceControl(key='internal', revision=1, payload={}))
        db.commit()
        assert not triggers.status(root)['pending']
        db.add(UnifiedFinanceNote(table_key='components', row_id='1', revision=2,
            note='合成测试', origin='erp', author='tester'))
        db.commit()
        assert triggers.status(root)['revision'] == 1
        assert triggers.status(root)['reasons'] == ['erp_note']


def test_settings_multirow_insert_and_empty_update_have_correct_scope(observed):
    root, engine = observed
    with Session(engine) as db:
        db.execute(insert(Setting).values([{'id': 1, 'key': 'other'}, {'id': 2, 'key': 'fin_tax_rate'}]))
        db.commit()
        assert triggers.status(root)['revision'] == 1
        db.execute(update(Order).where(Order.id == 999).values(amount=12)); db.commit()
        assert triggers.status(root)['revision'] == 1


def test_enqueue_failure_never_turns_a_committed_write_into_failure(observed, monkeypatch):
    root, engine = observed
    monkeypatch.setattr(triggers, 'mark_dirty', lambda *a, **kw: (_ for _ in ()).throw(OSError('test')))
    with Session(engine) as db:
        db.add(Order(id=1)); db.commit()
        assert db.get(Order, 1) is not None


def test_120_second_quiet_window_and_one_drain_per_burst(tmp_path, monkeypatch):
    activate(tmp_path)
    queued(tmp_path, monkeypatch, 1000)
    queued(tmp_path, monkeypatch, 1050)
    calls = []
    def runner(**kwargs):
        calls.append(True); return {'state': 'published', 'batch_id': 3}
    assert triggers.drain(root=tmp_path, now=1169, runner=runner)['state'] == 'debouncing'
    assert not calls
    assert triggers.drain(root=tmp_path, now=1170, runner=runner)['state'] == 'published'
    assert triggers.drain(root=tmp_path, now=1171, runner=runner)['state'] == 'idle'
    assert len(calls) == 1 and triggers.status(tmp_path)['completed_revision'] == 2


def test_disabled_queue_never_runs_or_discards_changes(tmp_path, monkeypatch):
    queued(tmp_path, monkeypatch)
    result = triggers.drain(root=tmp_path, now=1200, runner=lambda **kw: pytest.fail('disabled'))
    assert result['state'] == 'disabled' and triggers.status(tmp_path)['pending']


def test_busy_preserves_pending_without_spending_retry_budget(tmp_path, monkeypatch):
    activate(tmp_path); queued(tmp_path, monkeypatch)
    def busy(**kwargs):
        raise triggers.PipelineBusy('held')
    assert triggers.drain(root=tmp_path, now=1200, runner=busy)['state'] == 'already_running'
    state = triggers.status(tmp_path)
    assert state['pending'] and state['completed_revision'] == 0 and state['attempts'] == 0


def test_change_during_run_is_not_acknowledged_or_lost(tmp_path, monkeypatch):
    activate(tmp_path); queued(tmp_path, monkeypatch)
    def runner(**kwargs):
        queued(tmp_path, monkeypatch, 1201)
        return {'state': 'published', 'batch_id': 4}
    triggers.drain(root=tmp_path, now=1200, runner=runner)
    state = triggers.status(tmp_path)
    assert state['revision'] == 2 and state['completed_revision'] == 1
    assert state['pending'] and state['not_before'] == 1321


def test_financial_blocked_is_done_until_new_evidence(tmp_path, monkeypatch):
    activate(tmp_path); queued(tmp_path, monkeypatch)
    triggers.drain(root=tmp_path, now=1200, runner=lambda **kw: {'state': 'financial_blocked'})
    assert not triggers.status(tmp_path)['pending']
    queued(tmp_path, monkeypatch, 1300)
    assert triggers.status(tmp_path)['pending']


@pytest.mark.parametrize('run_state', ['failed', 'stale_source'])
def test_failure_and_stale_retries_are_bounded_and_new_changes_resume(tmp_path, monkeypatch, run_state):
    activate(tmp_path); queued(tmp_path, monkeypatch)
    runner = lambda **kw: {'state': run_state, 'error_code': 'synthetic_failure'}
    for now in [1200, 1320, 1620]:
        assert triggers.drain(root=tmp_path, now=now, runner=runner)['state'] == run_state
    state = triggers.status(tmp_path)
    assert state['state'] == 'needs_attention' and state['pending'] and state['attempts'] == 3
    assert triggers.drain(root=tmp_path, now=9999, runner=lambda **kw: pytest.fail('retry cap'))['state'] == 'needs_attention'
    queued(tmp_path, monkeypatch, 2000)
    assert triggers.status(tmp_path)['attempts'] == 0
    assert triggers.drain(root=tmp_path, now=2120, runner=lambda **kw: {'state': 'published'})['state'] == 'published'


def test_difference_does_not_repeat_an_identical_bad_formula(tmp_path, monkeypatch):
    activate(tmp_path); queued(tmp_path, monkeypatch)
    triggers.drain(root=tmp_path, now=1200, runner=lambda **kw: {'state': 'verification_failed'})
    assert triggers.status(tmp_path)['state'] == 'needs_attention'


@pytest.mark.parametrize('completed_state', ['published', 'financial_blocked'])
def test_daily_backstop_clears_exhausted_dirty_revision(tmp_path, monkeypatch, completed_state):
    activate(tmp_path); queued(tmp_path, monkeypatch)
    for now in [1200, 1320, 1620]:
        triggers.drain(root=tmp_path, now=now, runner=lambda **kw: {'state': 'failed'})
    assert triggers.status(tmp_path)['state'] == 'needs_attention'
    calls = []
    def synchronize(**kwargs):
        calls.append(kwargs); return {'state': completed_state, 'batch_id': 18}
    monkeypatch.setattr(triggers, 'state_directory', lambda: tmp_path)
    monkeypatch.setattr(runtime, 'synchronize', synchronize)
    result = triggers.daily_job()
    state = triggers.status(tmp_path)
    assert len(calls) == 1 and calls[0]['root'] == tmp_path
    assert result['state'] == completed_state and state['completed_revision'] == 1
    assert state['state'] == 'idle' and not state['pending'] and state['attempts'] == 0
    assert state['error_code'] is None and state['last_batch_id'] == 18


def test_daily_runs_once_with_no_pending_or_during_quiet_window(tmp_path, monkeypatch):
    activate(tmp_path)
    calls = []
    def runner(**kwargs):
        calls.append(True); return {'state': 'published'}
    assert triggers.drain(root=tmp_path, runner=runner, now=1000, force=True)['state'] == 'published'
    assert len(calls) == 1 and triggers.status(tmp_path)['completed_revision'] == 0
    queued(tmp_path, monkeypatch, 1001)
    assert triggers.drain(root=tmp_path, runner=runner, now=1002, force=True)['state'] == 'published'
    assert len(calls) == 2 and not triggers.status(tmp_path)['pending']


def test_daily_completion_keeps_new_revision_created_during_run(tmp_path, monkeypatch):
    activate(tmp_path); queued(tmp_path, monkeypatch)
    for now in [1200, 1320, 1620]:
        triggers.drain(root=tmp_path, now=now, runner=lambda **kw: {'state': 'failed'})
    def runner(**kwargs):
        queued(tmp_path, monkeypatch, 2001)
        return {'state': 'published'}
    result = triggers.drain(root=tmp_path, runner=runner, now=2000, force=True)
    state = triggers.status(tmp_path)
    assert result['trigger_revision'] == 1
    assert state['completed_revision'] == 1 and state['revision'] == 2
    assert state['pending'] and state['state'] == 'pending' and state['not_before'] == 2121


def test_daily_and_dirty_share_the_same_actual_os_lock(tmp_path, monkeypatch):
    activate(tmp_path); queued(tmp_path, monkeypatch)
    outcomes = []
    def runner(**kwargs):
        outcomes.append(triggers.drain(root=tmp_path, now=1500,
            runner=lambda **kw: pytest.fail('concurrent dirty calculation'))['state'])
        return {'state': 'published'}
    result = triggers.drain(root=tmp_path, runner=runner, now=1200, force=True)
    assert result['state'] == 'published' and outcomes == ['already_running']


def test_daily_force_still_obeys_activation_and_runtime_bootstrap_lock(tmp_path, monkeypatch):
    queued(tmp_path, monkeypatch)
    assert triggers.drain(root=tmp_path, now=1200, force=True,
        runner=lambda **kw: pytest.fail('disabled force'))['state'] == 'disabled'
    activate(tmp_path)
    # Default runner is the actual runtime, which encounters bootstrap.lock
    # before reading bindings, credentials or any old financial rows.
    with triggers._writer_lock(tmp_path / 'bootstrap.lock'):
        result = triggers.drain(root=tmp_path, now=1200, force=True)
    assert result['state'] == 'already_running'
    assert triggers.status(tmp_path)['completed_revision'] == 0


def test_failed_daily_is_one_attempt_and_does_not_reopen_minute_retry_loop(tmp_path, monkeypatch):
    activate(tmp_path); queued(tmp_path, monkeypatch)
    for now in [1200, 1320, 1620]:
        triggers.drain(root=tmp_path, now=now, runner=lambda **kw: {'state': 'failed'})
    calls = []
    def runner(**kwargs):
        calls.append(True); return {'state': 'failed'}
    assert triggers.drain(root=tmp_path, now=2000, runner=runner, force=True)['state'] == 'failed'
    assert len(calls) == 1 and triggers.status(tmp_path)['attempts'] == 3
    assert triggers.drain(root=tmp_path, now=9999, runner=runner)['state'] == 'needs_attention'
    assert len(calls) == 1


def test_daily_stale_without_prior_dirty_events_still_gets_bounded_successor(tmp_path):
    activate(tmp_path)
    first = triggers.drain(root=tmp_path, now=1000, force=True,
        runner=lambda **kw: {'state': 'stale_source'})
    assert first['state'] == 'stale_source'
    assert triggers.status(tmp_path)['pending']
    assert triggers.drain(root=tmp_path, now=1119,
        runner=lambda **kw: pytest.fail('quiet retry'))['state'] == 'retry_wait'
    assert triggers.drain(root=tmp_path, now=1120,
        runner=lambda **kw: {'state': 'published'})['state'] == 'published'
    assert not triggers.status(tmp_path)['pending']


def test_concurrent_events_are_retained_and_spooled_events_are_coalesced(tmp_path):
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(lambda _: triggers.mark_dirty('orders', tmp_path), range(18)))
    queued_count = sum(row['state'] == 'queued' for row in results)
    spooled_count = sum(row['state'] == 'spooled' for row in results)
    assert queued_count + spooled_count == 18
    assert triggers.status(tmp_path)['spooled_events'] == spooled_count
    triggers._merge_spool(tmp_path)
    state = triggers.status(tmp_path)
    assert state['revision'] == queued_count + bool(spooled_count)
    assert state['pending'] and state['spooled_events'] == 0


def test_late_spool_merge_cannot_shorten_latest_quiet_window(tmp_path, monkeypatch):
    queued(tmp_path, monkeypatch, 1500)
    (tmp_path / 'trigger-event-test.json').write_text(json.dumps({'at': 1000, 'reasons': ['erp_note']}))
    triggers._merge_spool(tmp_path)
    assert triggers.status(tmp_path)['not_before'] == 1620


def test_queue_lock_collision_is_spooled_and_later_merged(tmp_path, monkeypatch):
    activate(tmp_path); queued(tmp_path, monkeypatch)
    db = sqlite3.connect(tmp_path / 'triggers.sqlite')
    db.execute('BEGIN IMMEDIATE')
    try:
        assert triggers.mark_dirty('erp_note', tmp_path)['state'] == 'spooled'
    finally:
        db.rollback(); db.close()
    assert triggers.status(tmp_path)['spooled_events'] == 1
    triggers.drain(root=tmp_path, now=1200, runner=lambda **kw: {'state': 'published'})
    state = triggers.status(tmp_path)
    assert state['revision'] == state['completed_revision'] == 2
    assert state['spooled_events'] == 0


@pytest.mark.parametrize('job_id', ['unified_finance_daily', 'unified_finance_dirty', 'unified_finance_notes_poll'])
def test_new_finance_failure_writes_job_log_but_never_external_alert(tmp_path, monkeypatch, job_id):
    from app import database
    from app.models.scheduled_job import ScheduledJobRun
    from app.services import scheduler
    engine = create_engine('sqlite:///' + (tmp_path / 'jobs.sqlite').as_posix())
    ScheduledJobRun.__table__.create(engine)
    monkeypatch.setattr(database, 'SessionLocal', sessionmaker(bind=engine))
    notifications = []
    monkeypatch.setattr(scheduler, '_maybe_alert_repeated_failure', lambda *args: notifications.append(args))
    for _ in range(3):
        scheduler._run_with_logging(job_id, 'synthetic job', lambda db: {'state': 'failed', '_run_status': 'fail', '_error': 'synthetic'})
    with Session(engine) as db:
        rows = list(db.scalars(select(ScheduledJobRun)))
        assert len(rows) == 3 and all(row.status == 'fail' for row in rows)
    assert not notifications
    engine.dispose()
