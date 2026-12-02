"""Bounded staging stays in one caller-owned transaction, including failures."""
import copy

import pytest
from sqlalchemy import create_engine, event, func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.unified_finance import ShadowFinanceBase, UnifiedFinanceBatch, UnifiedFinanceControl, UnifiedFinanceRow
from app.services import unified_finance_store as store


@pytest.fixture
def engine(tmp_path):
    engine = create_engine('sqlite:///' + (tmp_path/'bounded.sqlite').as_posix())
    ShadowFinanceBase.metadata.create_all(engine)
    with engine.begin() as db:
        db.execute(text('CREATE TABLE untouched_legacy (id INTEGER PRIMARY KEY, amount INTEGER)'))
        db.execute(text('INSERT INTO untouched_legacy VALUES (1, 4567)'))
    yield engine
    engine.dispose()


def inputs(count=1203, duplicate=False):
    snapshot = {'as_of': '2026-12-03', 'source_version': 'bounded-fixture', 'normalized': {}}
    rows = [{'id': f'row-{i:05}', 'cost_cents': i, 'label': '合成落库检查'} for i in range(count)]
    if duplicate:
        rows[-1]['id'] = rows[0]['id']
    result = {'formula_version': 'test-v1', 'can_publish': True, 'totals': {'profit_cents': 100},
        'datasets': {'items': rows, 'empty': []}, 'input_hash': store.digest(snapshot)}
    result['result_hash'] = store.digest(result)
    return snapshot, result


def counts(engine):
    with Session(engine) as db:
        return tuple(db.scalar(select(func.count()).select_from(model))
            for model in (UnifiedFinanceBatch, UnifiedFinanceRow, UnifiedFinanceControl))


def test_pending_rows_are_bounded_invisible_until_caller_commit_and_digested_once(engine, monkeypatch):
    snapshot, result = inputs()
    original = copy.deepcopy((snapshot, result))
    digests = {}; real_digest = store.digest
    def counted(value):
        if isinstance(value, dict) and str(value.get('id', '')).startswith('row-'):
            digests[value['id']] = digests.get(value['id'], 0) + 1
        return real_digest(value)
    monkeypatch.setattr(store, 'digest', counted)
    flushes = []; commits = []
    with Session(engine, autoflush=False) as db:
        def before(session, *args):
            flushes.append(sum(isinstance(row, UnifiedFinanceRow) for row in session.new))
        def after(session, *args):
            assert counts(engine) == (0, 0, 0), 'a flush must not publish a partial batch'
        event.listen(db, 'before_flush', before)
        event.listen(db, 'after_flush_postexec', after)
        event.listen(db, 'after_commit', lambda session: commits.append(True))
        batch = store.stage(db, snapshot, result)
        assert len([n for n in flushes if n]) >= 3
        assert max(flushes) <= store._STAGE_FLUSH_ROWS
        assert digests == {f'row-{i:05}': 1 for i in range(1203)}
        assert not commits
        assert batch.source_manifest['counts']['items'] == 1203
        pairs = [(row['id'], real_digest(row)) for row in result['datasets']['items']]
        assert batch.source_manifest['row_sets']['items'] == real_digest(sorted(pairs))
        assert batch.source_manifest['row_sets']['empty'] == real_digest([])
        batch_id = batch.id
        db.commit()
        assert commits == [True]
        assert counts(engine) == (1, 1203, 1)
        assert store.stage(db, snapshot, result).id == batch_id
        assert counts(engine) == (1, 1203, 1)
    assert (snapshot, result) == original
    with engine.connect() as db:
        assert db.execute(text('SELECT amount FROM untouched_legacy WHERE id=1')).scalar_one() == 4567


def test_late_duplicate_after_multiple_flushes_rolls_back_entire_new_batch(engine):
    snapshot, result = inputs(duplicate=True)
    flushed = []
    with Session(engine, autoflush=False) as db:
        event.listen(db, 'after_flush_postexec', lambda session, *args: flushed.append(
            session.scalar(select(func.count()).select_from(UnifiedFinanceRow))))
        with pytest.raises(ValueError, match='duplicate_result_identity'):
            with db.begin():
                store.stage(db, snapshot, result)
        assert max(flushed) >= 1000
        assert counts(engine) == (0, 0, 0)
    with engine.connect() as db:
        assert db.execute(text('SELECT amount FROM untouched_legacy WHERE id=1')).scalar_one() == 4567


def test_database_failure_after_multiple_flushes_cannot_commit_partial_batch(engine):
    with engine.begin() as db:
        db.execute(text("CREATE TRIGGER reject_fixture BEFORE INSERT ON unified_finance_rows WHEN NEW.row_id='row-01001' BEGIN SELECT RAISE(ABORT, 'synthetic_disk_write_rejection'); END"))
    snapshot, result = inputs()
    with Session(engine, autoflush=False) as db:
        with pytest.raises(IntegrityError, match='synthetic_disk_write_rejection'):
            with db.begin():
                store.stage(db, snapshot, result)
        assert counts(engine) == (0, 0, 0)


def test_failed_new_batch_preserves_previously_committed_batch_and_note_versions(engine):
    with Session(engine, autoflush=False) as db:
        first_snapshot, first_result = inputs(2)
        first = store.stage(db, first_snapshot, first_result)
        store.add_note(db, table_key='items', row_id='row-00000', note='existing note', expected_revision=0, author='fixture')
        first_id = first.id; first_manifest = copy.deepcopy(first.source_manifest)
        db.commit()
        snapshot, result = inputs(duplicate=True)
        snapshot['note_revision'] = 1
        result['input_hash'] = store.digest(snapshot)
        result['result_hash'] = store.digest({k:v for k,v in result.items() if k != 'result_hash'})
        with pytest.raises(ValueError, match='duplicate_result_identity'):
            with db.begin():
                store.stage(db, snapshot, result)
    assert counts(engine) == (1, 2, 1)
    with Session(engine) as db:
        assert db.get(UnifiedFinanceBatch, first_id).source_manifest == first_manifest
        assert store.latest_notes(db, 'items')['row-00000'] == {'note': 'existing note', 'row_version': 1}
        assert store.control(db, 'publication').revision == 1


def test_actual_pipeline_records_failure_without_committing_flushed_financial_rows(engine, tmp_path, monkeypatch):
    from app.services.unified_finance_pipeline import run_shadow
    from tests.test_unified_finance_pipeline import Adapter, source
    monkeypatch.setattr(store, '_STAGE_FLUSH_ROWS', 2)
    with engine.begin() as db:
        db.execute(text("CREATE TRIGGER reject_pipeline BEFORE INSERT ON unified_finance_rows WHEN NEW.table_key='input_orders' BEGIN SELECT RAISE(ABORT, 'synthetic_late_pipeline_write_failure'); END"))
    adapter = Adapter()
    observed_rows = []
    with Session(engine, autoflush=False) as db:
        event.listen(db, 'after_flush_postexec', lambda session, *args: observed_rows.append(
            session.scalar(select(func.count()).select_from(UnifiedFinanceRow))))
        receipt = run_shadow(db, capture=source, adapter=adapter, run_key='bounded-late-failure',
            publish=True, lock_path=tmp_path/'pipeline.lock')
        assert receipt['state'] == 'failed' and not receipt['published']
        assert max(observed_rows) >= 2
        assert adapter.preparations == adapter.executions == 0
        assert db.scalar(select(func.count()).select_from(UnifiedFinanceBatch)) == 0
        assert db.scalar(select(func.count()).select_from(UnifiedFinanceRow)) == 0
        assert store.control(db, 'run:bounded-late-failure').payload['state'] == 'failed'
