"""Real independent SQLite Sessions: stale reads cannot authorize publication."""
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.models.unified_finance import ShadowFinanceBase, UnifiedFinanceBatch, UnifiedFinanceNote
from app.services import unified_finance_store as store
from tests.test_unified_finance_store import stage, evidence


@pytest.fixture
def engine(tmp_path):
    value = create_engine('sqlite:///' + (tmp_path / 'concurrent.sqlite').as_posix())
    ShadowFinanceBase.metadata.create_all(value)
    with value.connect() as connection:
        connection.exec_driver_sql('PRAGMA journal_mode=WAL')
    yield value
    value.dispose()


def test_note_commit_after_publication_read_blocks_atomic_pointer_switch(engine, monkeypatch):
    with Session(engine, autoflush=False) as publisher:
        batch = stage(publisher); ev = evidence(publisher, batch); batch_id = batch.id
        publisher.commit()
        original = store.control
        injected = False
        def interleave(db, key, **kwargs):
            nonlocal injected
            value = original(db, key, **kwargs)
            if db is publisher and key == 'publication' and not injected:
                injected = True
                with Session(engine) as editor:
                    store.add_note(editor, table_key='components', row_id='c1', note='AI软件',
                        expected_revision=0, author='editor')
                    editor.commit()
            return value
        monkeypatch.setattr(store, 'control', interleave)
        with pytest.raises(ValueError, match='publication_changed_recalculate'):
            store.verify_and_publish(publisher, batch_id, ev)
        publisher.rollback()
        publisher.expire_all()
        assert publisher.get(UnifiedFinanceBatch, batch_id).status == 'draft'
        assert original(publisher, 'publication').revision == 1
        assert original(publisher, 'publication').payload == {}


def test_two_editors_with_cached_revision_cannot_lose_global_increment(engine):
    with Session(engine) as first, Session(engine) as second:
        stage(first); first.commit()
        cached_first = store.control(first, 'publication')
        cached_second = store.control(second, 'publication')
        assert cached_first.revision == cached_second.revision == 0
        store.add_note(first, table_key='components', row_id='a', note='first', expected_revision=0, author='a')
        first.commit()
        # The second Session intentionally still has publication revision zero.
        assert cached_second.revision == 0
        store.add_note(second, table_key='components', row_id='b', note='second', expected_revision=0, author='b')
        second.commit()
    with Session(engine) as check:
        assert store.control(check, 'publication').revision == 2
        assert len(check.scalars(select(UnifiedFinanceNote)).all()) == 2


def test_newer_publisher_commits_after_older_pointer_read_cannot_be_replaced(engine, monkeypatch):
    with Session(engine, autoflush=False) as older:
        old = stage(older, 'old'); old_ev = evidence(older, old); old_id = old.id
        new = stage(older, 'new'); new_ev = evidence(older, new); new_id = new.id
        older.commit()
        original = store.control
        injected = False
        def interleave(db, key, **kwargs):
            nonlocal injected
            value = original(db, key, **kwargs)
            if db is older and key == 'publication' and not injected:
                injected = True
                with Session(engine) as newer:
                    store.verify_and_publish(newer, new_id, new_ev)
                    newer.commit()
            return value
        monkeypatch.setattr(store, 'control', interleave)
        with pytest.raises(ValueError, match='publication_changed_recalculate'):
            store.verify_and_publish(older, old_id, old_ev)
        older.rollback()
        older.expire_all()
        assert original(older, 'publication').payload['batch_id'] == new_id
        assert older.get(UnifiedFinanceBatch, old_id).status == 'draft'


def test_atomic_bump_is_visible_across_sessions_and_rolls_back_with_conflict(engine):
    with Session(engine) as first, Session(engine) as second:
        assert store.bump_note_revision(first) == 1
        first.commit()
        assert store.bump_note_revision(second) == 2
        second.rollback()
        first.expire_all()
        assert store.control(first, 'publication').revision == 1
