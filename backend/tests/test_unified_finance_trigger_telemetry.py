"""Real model commits must not let financial job logs wake their own job."""
from types import SimpleNamespace
import json

import pytest
from sqlalchemy import create_engine, delete, event, func, insert, select, update
from sqlalchemy.orm import Session, sessionmaker

from app.models.order import Order
from app.models.scheduled_job import ScheduledJobRun
from app.models.system_health import SystemHealthLog
from app.models.unified_finance import ShadowFinanceBase
from app.services import unified_finance_triggers as triggers
from app.services import unified_finance_runtime as runtime
from app.services.unified_finance_pipeline import run_daily_shadow
from tests.test_unified_finance_pipeline import Adapter, source


@pytest.fixture()
def observed_real_models(tmp_path, monkeypatch):
    root=tmp_path/'queue'
    monkeypatch.setattr(triggers,'state_directory',lambda:root)
    monkeypatch.setattr(triggers,'_last_enqueue_error',None)
    added=[(name,fn) for name,fn in triggers._LISTENERS if not event.contains(Session,name,fn)]
    triggers.install_listeners()
    legacy=create_engine('sqlite:///:memory:')
    for model in (Order,SystemHealthLog,ScheduledJobRun):
        model.__table__.create(legacy)
    shadow=create_engine('sqlite:///:memory:')
    ShadowFinanceBase.metadata.create_all(shadow)
    factory=sessionmaker(bind=legacy,autoflush=False)
    import app.database
    monkeypatch.setattr(app.database,'SessionLocal',factory)
    yield SimpleNamespace(root=root,legacy=legacy,shadow=shadow,session=factory)
    for name,fn in added:
        if event.contains(Session,name,fn):event.remove(Session,name,fn)
    legacy.dispose();shadow.dispose()


LOGS=[(SystemHealthLog,{'check_name':'db','status':'ok'}),
      (ScheduledJobRun,{'job_id':'unified_finance_daily','job_label':'合成测试','status':'ok'})]


@pytest.mark.parametrize('model,payload',LOGS)
def test_real_log_orm_insert_update_delete_do_not_enqueue(observed_real_models,model,payload):
    env=observed_real_models
    with env.session() as db:
        row=model(**payload);db.add(row);db.commit()
        assert db.scalar(select(func.count()).select_from(model))==1
        row.status='fail';db.commit()
        assert db.scalar(select(model.status))=='fail'
        db.delete(row);db.commit()
        assert db.scalar(select(func.count()).select_from(model))==0
    assert triggers.status(env.root)['revision']==0
    assert not triggers.status(env.root)['pending'] and not env.root.exists()


@pytest.mark.parametrize('model,payload',LOGS)
def test_real_log_session_execute_insert_update_delete_do_not_enqueue(observed_real_models,model,payload):
    env=observed_real_models
    with env.session() as db:
        db.execute(insert(model),[{'id':1,**payload},{'id':2,**payload}]);db.commit()
        assert db.scalar(select(func.count()).select_from(model))==2
        db.execute(update(model).values(status='fail'));db.commit()
        assert set(db.scalars(select(model.status)))=={'fail'}
        db.execute(delete(model));db.commit()
        assert db.scalar(select(func.count()).select_from(model))==0
    assert triggers.status(env.root)['revision']==0
    assert not triggers.status(env.root)['pending'] and not env.root.exists()


def test_real_order_changes_still_enqueue_when_mixed_with_log_commits(observed_real_models):
    env=observed_real_models
    with env.session() as db:
        row=Order(order_no='SYNTH-NOT-REAL',platform='合成测试',paid_amount=100)
        db.add_all([row,SystemHealthLog(check_name='db',status='ok')]);db.commit()
        assert triggers.status(env.root)['revision']==1
        row.paid_amount=101
        db.add(ScheduledJobRun(job_id='unified_finance_dirty',job_label='合成测试',status='ok'));db.commit()
        assert triggers.status(env.root)['revision']==2
        db.execute(update(Order).values(paid_amount=102));db.commit()
        assert triggers.status(env.root)['revision']==3
        db.execute(delete(Order));db.rollback()
        assert triggers.status(env.root)['revision']==3
        db.execute(delete(Order));db.commit()
    state=triggers.status(env.root)
    assert state['revision']==4 and state['reasons']==['orders'] and state['pending']


def test_logged_daily_pipeline_and_dirty_poll_cannot_requeue_themselves(observed_real_models,monkeypatch):
    from app.services.scheduler import _run_with_logging
    env=observed_real_models
    env.root.mkdir()
    (env.root/'activation.json').write_text(json.dumps({'tenant':'panse','mode':'shadow',
        'legacy_switch':False,'enabled':True}),encoding='utf-8')
    calls=[]
    def local_synchronize(**kwargs):
        calls.append(kwargs)
        # Real telemetry commits during the calculation, followed by the real
        # scheduler's own ScheduledJobRun commit after the queue is completed.
        with env.session() as db:
            db.add(SystemHealthLog(check_name='db',status='ok'));db.commit()
        with Session(env.shadow,autoflush=False) as db:
            return run_daily_shadow(db,capture=source,adapter=Adapter(),publish=False,
                as_of='2026-12-03',lock_path=env.root/'synthetic-pipeline.lock')
    monkeypatch.setattr(runtime,'synchronize',local_synchronize)
    _run_with_logging('unified_finance_daily','合成财务测试',triggers.daily_job)
    _run_with_logging('unified_finance_dirty','合成队列测试',triggers.drain_job)
    _run_with_logging('unified_finance_dirty','合成队列测试',triggers.drain_job)
    with env.session() as db:
        rows=db.scalars(select(ScheduledJobRun).order_by(ScheduledJobRun.id)).all()
        assert len(rows)==3 and all(row.status=='ok' for row in rows)
        assert rows[0].result_summary['state']=='verified_preview'
        assert [row.result_summary['state'] for row in rows[1:]]==['idle','idle']
        assert db.scalar(select(func.count()).select_from(SystemHealthLog))==1
    state=triggers.status(env.root)
    assert len(calls)==1 and state['revision']==state['completed_revision']==0
    assert state['state']=='idle' and not state['pending']


def test_catalog_log_sources_are_not_financial_commit_sources():
    from app.services.unified_finance_source_catalog import SOURCE_TABLES as catalog_sources
    logs={'system_health_logs','scheduled_job_runs'}
    assert logs <= set(catalog_sources)
    assert logs.isdisjoint(triggers.SOURCE_TABLES)
