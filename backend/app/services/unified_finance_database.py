"""One persistent, isolated database for API, notes and scheduled shadow runs."""
import os
from functools import lru_cache
from pathlib import Path

from sqlalchemy import create_engine, event, inspect
from sqlalchemy.orm import Session

from app.models.unified_finance import ShadowFinanceBase


def state_directory():
    default=Path('/app/storage/unified-finance-shadow') if Path('/app/storage').is_dir() else Path(__file__).resolve().parents[2]/'data/unified-finance-shadow'
    return Path(os.environ.get('UNIFIED_FINANCE_STATE_DIR') or default).resolve()


@lru_cache(maxsize=1)
def shadow_engine():
    root=state_directory();root.mkdir(parents=True,exist_ok=True)
    engine=create_engine('sqlite:///'+(root/'shadow.sqlite').as_posix(),connect_args={'check_same_thread':False,'timeout':30})
    @event.listens_for(engine,'connect')
    def configure(connection,record):
        connection.execute('PRAGMA journal_mode=WAL')
        connection.execute('PRAGMA busy_timeout=30000')
        connection.execute('PRAGMA foreign_keys=ON')
    existing=set(inspect(engine).get_table_names())
    if existing-set(ShadowFinanceBase.metadata.tables):
        engine.dispose();raise RuntimeError('refusing_non_shadow_database')
    ShadowFinanceBase.metadata.create_all(engine)
    return engine


def get_shadow_db():
    with Session(shadow_engine(),autoflush=False) as db:
        yield db
