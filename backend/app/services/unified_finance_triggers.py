"""Coalesce committed financial changes; never calculate inside a business transaction.

The tiny queue is independent of the old ledger and shadow result database.
Session ORM writes and Session.execute(Insert/Update/Delete) are observed. Raw
text SQL, direct Connection writes, COPY and legacy bulk mapping APIs are not;
their callers can use mark_dirty after commit, and the daily run is a backstop.
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from uuid import uuid4

from sqlalchemy import event, inspect, select
from sqlalchemy.orm import Session

from app.services.unified_finance_database import state_directory
from app.services.unified_finance_pipeline import PipelineBusy, _writer_lock
from app.services.unified_finance_source import SETTING_KEYS, SOURCE_TABLES
from app.services.unified_finance_hash import NONFINANCIAL_FIELDS

QUIET_SECONDS = 120
MAX_ATTEMPTS = 3
RETRY_SECONDS = (120, 300, 900)
_INFO = '_unified_finance_committed_changes'
_logger = logging.getLogger(__name__)
_last_enqueue_error = None


def _empty():
    return {'revision': 0, 'completed_revision': 0, 'state': 'idle', 'reasons': [],
            'requested_at': None, 'not_before': None, 'attempts': 0,
            'running_revision': None, 'last_run_state': None, 'last_batch_id': None,
            'error_code': None}


def _root(root):
    return Path(root) if root is not None else state_directory()


def _edit(root, action):
    root.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(root / 'triggers.sqlite', timeout=0.25)) as db:
        db.execute('CREATE TABLE IF NOT EXISTS trigger_queue (id INTEGER PRIMARY KEY CHECK(id=1), payload TEXT NOT NULL)')
        db.execute('BEGIN IMMEDIATE')
        row = db.execute('SELECT payload FROM trigger_queue WHERE id=1').fetchone()
        value = json.loads(row[0]) if row else _empty()
        result = action(value)
        db.execute('INSERT INTO trigger_queue(id,payload) VALUES(1,?) ON CONFLICT(id) DO UPDATE SET payload=excluded.payload',
                   (json.dumps(value, sort_keys=True, allow_nan=False),))
        db.commit()
        return result if result is not None else value


def _enqueue(root, reasons, now):
    def update(value):
        latest = max(now, value.get('requested_at') or now)
        value.update(revision=value['revision'] + 1, requested_at=latest,
                     not_before=latest + QUIET_SECONDS, attempts=0, error_code=None)
        value['reasons'] = sorted(set(value.get('reasons', [])) | set(reasons))[:64]
        if value.get('running_revision') is None:
            value['state'] = 'pending'
    return _edit(root, update)


def mark_dirty(reason, root=None):
    """Persist a wake-up only; never inspect source rows, run formulas or send messages.

    Call only after a successful commit. Reasons contain table/event names, not
    row IDs, remarks or money. A queue-lock collision is retained in a small
    atomic spool file so a busy calculator cannot lose a committed change.
    """
    global _last_enqueue_error
    root = _root(root)
    allowed = set(SOURCE_TABLES) | {'financial_settings', 'erp_note', 'feishu_note', 'feishu_notes_changed', 'source_changed', 'daily'}
    reasons = reason if isinstance(reason, (list, tuple, set)) else [reason]
    reasons = sorted({r if r in allowed else 'source_changed' for r in reasons})
    now = time.time()
    try:
        result = _enqueue(root, reasons, now)
        _last_enqueue_error = None
        return {'state': 'queued', 'revision': result['revision']}
    except Exception:
        try:
            root.mkdir(parents=True, exist_ok=True)
            path = root / ('trigger-event-' + uuid4().hex + '.json')
            temporary = path.with_suffix('.tmp')
            with temporary.open('w', encoding='utf-8') as stream:
                json.dump({'reasons': reasons, 'at': now}, stream)
                stream.flush()
                os.fsync(stream.fileno())
            temporary.replace(path)
            return {'state': 'spooled'}
        except Exception:
            _last_enqueue_error = 'finance_trigger_queue_unavailable'
            _logger.error('finance_trigger_queue_unavailable; daily reconciliation remains the backstop')
            return {'state': 'queue_unavailable', 'error_code': _last_enqueue_error}


def status(root=None):
    """Read only the small queue; this API never starts a calculation."""
    root = _root(root)
    path = root / 'triggers.sqlite'
    value = _empty()
    try:
        if path.is_file():
            with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=0.25)) as db:
                row = db.execute('SELECT payload FROM trigger_queue WHERE id=1').fetchone()
                if row:
                    value.update(json.loads(row[0]))
        spool = list(root.glob('trigger-event-*.json')) if root.exists() else []
        value['spooled_events'] = len(spool)
        # A daily attempt can start with no dirty revision. Its unfinished
        # attempt still needs the same bounded retry/attention lifecycle.
        value['pending'] = (value['revision'] > value['completed_revision'] or bool(spool)
                            or value['state'] in {'pending', 'running', 'retry_wait', 'needs_attention'})
        if _last_enqueue_error:
            value['error_code'] = _last_enqueue_error
        return value
    except Exception:
        return {**value, 'state': 'queue_unavailable', 'pending': True,
                'error_code': 'finance_trigger_queue_unavailable'}


def _merge_spool(root):
    paths = sorted(root.glob('trigger-event-*.json'))
    if not paths:
        return
    values = [json.loads(path.read_text(encoding='utf-8')) for path in paths]
    _enqueue(root, {reason for value in values for reason in value['reasons']}, max(value['at'] for value in values))
    for path in paths:
        path.unlink()


def drain(*, root=None, runner=None, now=None, force=False):
    """One bounded attempt; force is one scheduled daily backstop, not a retry loop.

    Daily work bypasses only queue quiet/retry gates. Activation, the drain
    lock, runtime bootstrap lock and publication checks still apply.
    """
    from app.services import unified_finance_runtime as runtime
    root = _root(root)
    supplied_now = now
    now = time.time() if supplied_now is None else supplied_now
    config = runtime.read_activation(root)
    if not config.get('enabled'):
        return {'state': 'disabled', '_run_status': 'skipped', 'production_unchanged': True}
    try:
        with _writer_lock(root / 'trigger-drain.lock'):
            _merge_spool(root)
            current = status(root)
            if current['state'] == 'queue_unavailable':
                return {**current, '_run_status': 'fail', '_error': current['error_code']}
            if not force and not current['pending']:
                return {'state': 'idle', 'revision': current['revision']}
            if not force and current['attempts'] >= MAX_ATTEMPTS:
                return {'state': 'needs_attention', 'revision': current['revision'], '_run_status': 'skipped'}
            if not force and current.get('not_before') and now < current['not_before']:
                return {'state': 'debouncing' if current['attempts'] == 0 else 'retry_wait', 'revision': current['revision']}
            target = current['revision']
            def claim(value):
                nonlocal target
                if force:
                    target = value['revision']
                elif value['revision'] != target or (value.get('not_before') or 0) > now:
                    return False
                value.update(state='running', running_revision=target, run_started_at=now)
                return True
            if not _edit(root, claim):
                return {'state': 'debouncing'}
            try:
                outcome = (runner or runtime.synchronize)(root=root)
            except PipelineBusy:
                outcome = {'state': 'already_running'}
            except Exception as exc:
                outcome = {'state': 'failed', 'error_code': type(exc).__name__}
            completed = outcome.get('state') in {'published', 'verified_preview', 'financial_blocked', 'preview_ready'}
            busy = outcome.get('state') in {'already_running', 'disabled'}
            finished = time.time() if supplied_now is None else now
            def finish(value):
                value.update(running_revision=None, last_run_state=outcome.get('state'),
                             last_batch_id=outcome.get('batch_id'), last_finished_at=finished)
                if completed:
                    value['completed_revision'] = max(value['completed_revision'], target)
                newer = value['revision'] > target
                if newer:
                    value['state'] = 'pending'
                    return
                if completed:
                    value.update(state='idle', reasons=[], attempts=0, not_before=None, error_code=None)
                elif busy:
                    value.update(state='needs_attention' if value['attempts'] >= MAX_ATTEMPTS else 'pending', not_before=finished + 60)
                else:
                    attempts = min(MAX_ATTEMPTS, value['attempts'] + 1)
                    permanent = outcome.get('state') in {'verification_failed', 'stale_formula'}
                    value.update(attempts=MAX_ATTEMPTS if permanent else attempts,
                                 state='needs_attention' if permanent or attempts >= MAX_ATTEMPTS else 'retry_wait',
                                 not_before=None if permanent or attempts >= MAX_ATTEMPTS else finished + RETRY_SECONDS[attempts - 1],
                                 error_code=outcome.get('error_code') or outcome.get('state') or 'unknown_result')
            _edit(root, finish)
            return {**outcome, 'trigger_revision': target, 'queue': status(root)}
    except PipelineBusy:
        return {'state': 'already_running', '_run_status': 'skipped'}


def _job(*, daily=False):
    try:
        result = drain(force=daily)
        if result.get('state') in {'failed', 'verification_failed', 'stale_formula'}:
            result.update(_run_status='fail', _error=result.get('error_code') or result['state'])
        elif result.get('state') in {'stale_source', 'already_running', 'needs_attention', 'disabled'}:
            result.update(_run_status='skipped')
        return result
    except Exception as exc:
        return {'state': 'failed', '_run_status': 'fail', '_error': type(exc).__name__}


def drain_job(_legacy_session=None):
    return _job()


def daily_job(_legacy_session=None):
    """Exactly one daily synchronize through the same queue ownership lock."""
    return _job(daily=True)


def _remember(session, reasons):
    transaction = session.get_nested_transaction() or session.get_transaction()
    if transaction is not None and reasons:
        session.info.setdefault(_INFO, {}).setdefault(transaction, set()).update(reasons)


def _before_flush(session, flush_context, instances):
    reasons = set()
    for obj in set(session.new) | set(session.dirty) | set(session.deleted):
        if obj in session.dirty and not session.is_modified(obj, include_collections=False):
            continue
        name = getattr(getattr(obj, '__table__', None), 'name', '')
        if name in SOURCE_TABLES:
            if obj not in session.new and obj not in session.deleted and name in NONFINANCIAL_FIELDS:
                changed = {attr.key for attr in inspect(obj).attrs if attr.history.has_changes()}
                changed.update(column.name for column in obj.__table__.columns
                               if column.onupdate is not None or column.server_onupdate is not None)
                if changed and changed <= NONFINANCIAL_FIELDS[name]:
                    continue
            reasons.add(name)
        elif name == 'system_settings':
            state = inspect(obj)
            keys = {getattr(obj, 'key', None)} | set(state.attrs.key.history.deleted)
            # Assignment to an expired attribute has no deleted history. Read
            # only this settings row's old key before its pending rename.
            if state.identity and state.attrs.key.history.has_changes() and not (keys & SETTING_KEYS):
                try:
                    table = obj.__table__
                    query = select(table.c.key).where(*(column == value for column, value in zip(table.primary_key.columns, state.identity)))
                    keys.add(session.connection().execute(query).scalar_one_or_none())
                except Exception:
                    reasons.add('financial_settings')
            if keys & SETTING_KEYS:
                reasons.add('financial_settings')
        elif name == 'unified_finance_notes' and obj in session.new and getattr(obj, 'origin', None) == 'erp':
            reasons.add('erp_note')
    _remember(session, reasons)


def _settings_dml_touches_finance(state, table):
    statement = state.statement
    values = getattr(statement, '_values', None) or {}
    # Inserting/updating a key into the financial whitelist must also be seen.
    pairs = {getattr(key, 'name', key): getattr(value, 'value', value) for key, value in values.items()}
    parameters = list(state.parameters) if isinstance(state.parameters, list) else [state.parameters or {}]
    for group in getattr(statement, '_multi_values', ()):
        parameters += [{getattr(key, 'name', key): getattr(value, 'value', value) for key, value in row.items()}
                       for row in group if isinstance(row, dict)]
    if pairs.get('key') in SETTING_KEYS or any(p.get('key') in SETTING_KEYS for p in parameters):
        return True
    if state.is_insert:
        return False
    query = select(table.c.key).where(table.c.key.in_(SETTING_KEYS), *getattr(statement, '_where_criteria', ())).limit(1)
    # Only the small settings whitelist is checked; no financial source scan.
    return any(state.session.connection().execute(query, p).first() is not None for p in parameters)


def _reminder_only_update(state, table):
    """Only a known explicit UPDATE can skip wake-up; unknown DML stays strict."""
    excluded = NONFINANCIAL_FIELDS.get(getattr(table, 'name', ''))
    if not state.is_update or not excluded or state.parameters:
        return False
    values = getattr(state.statement, '_values', None)
    if not values:
        return False
    changed = {getattr(key, 'name', key) for key in values}
    changed.update(column.name for column in table.columns
                   if column.onupdate is not None or column.server_onupdate is not None)
    return bool(changed) and changed <= excluded


def _orm_execute(state):
    if not (state.is_insert or state.is_update or state.is_delete):
        return state.invoke_statement()
    table = getattr(state.statement, 'table', None)
    name = getattr(table, 'name', '')
    reasons = {name} if name in SOURCE_TABLES else set()
    if reasons and _reminder_only_update(state, table):
        reasons.clear()
    if name == 'system_settings':
        try:
            if _settings_dml_touches_finance(state, table):
                reasons.add('financial_settings')
        except Exception:
            # An unusual expression must not block the business write. Broaden
            # this one settings wake-up rather than silently miss a change.
            reasons.add('financial_settings')
    result = state.invoke_statement()
    if getattr(result, 'rowcount', None) != 0:
        _remember(state.session, reasons)
    return result


def _after_commit(session):
    transaction = session.get_nested_transaction() or session.get_transaction()
    buckets = session.info.get(_INFO, {})
    reasons = buckets.pop(transaction, set())
    if transaction is not None and transaction.nested:
        buckets.setdefault(transaction.parent, set()).update(reasons)
    elif reasons:
        try:
            mark_dirty(reasons)
        except Exception:
            # Observing a committed transaction must never turn its HTTP result
            # into a failure and cause an importer to replay a successful write.
            _logger.error('finance_trigger_after_commit_failed')


def _after_rollback(session, previous_transaction):
    buckets = session.info.get(_INFO, {})
    buckets.pop(previous_transaction, None)
    if previous_transaction.parent is None:
        session.info.pop(_INFO, None)


def _after_end(session, transaction):
    if transaction.parent is None:
        session.info.pop(_INFO, None)


_LISTENERS = [('before_flush', _before_flush), ('do_orm_execute', _orm_execute),
              ('after_commit', _after_commit), ('after_soft_rollback', _after_rollback),
              ('after_transaction_end', _after_end)]


def install_listeners():
    """Idempotent startup registration; no threads, source reads or calculations."""
    for name, callback in _LISTENERS:
        if not event.contains(Session, name, callback):
            event.listen(Session, name, callback)
