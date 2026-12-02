import json

import pytest

from app.services import unified_finance_runtime as runtime


def test_daily_reporting_year_rolls_forward_and_historical_override_is_explicit():
    assert runtime.reporting_year('2027-01-01')==2027
    assert runtime.reporting_year('2027-01-01',2026,force=True)==2026
    for value,force in [(2026,False),(2028,True),(True,True)]:
        with pytest.raises(ValueError,match='historical_report_year'):
            runtime.reporting_year('2027-01-01',value,force=force)


def test_disabled_runtime_does_not_open_any_account(tmp_path):
    def forbidden(**kw):
        pytest.fail('must not open credentials or legacy database')
    assert runtime.synchronize(root=tmp_path, source_factory=forbidden)['state']=='disabled'


@pytest.mark.parametrize('bad',[
    {'tenant':'fuge','mode':'shadow','legacy_switch':False,'enabled':True},
    {'tenant':'panse','mode':'production','legacy_switch':False,'enabled':True},
    {'tenant':'panse','mode':'shadow','legacy_switch':True,'enabled':True},
    {'tenant':'panse','mode':'shadow','enabled':True},
])
def test_wrong_tenant_or_old_ledger_switch_is_rejected(tmp_path,bad):
    runtime.write_json(tmp_path/'activation.json',bad)
    with pytest.raises(ValueError):
        runtime.synchronize(root=tmp_path,source_factory=lambda **kw:pytest.fail('must not read source'))


def test_manual_run_still_requires_explicit_panse_binding(tmp_path):
    with pytest.raises(ValueError,match='tenant_activation_required'):
        runtime.synchronize(root=tmp_path,force=True)


def test_enabled_runner_does_not_discover_or_create_unbound_base(tmp_path):
    runtime.write_json(tmp_path/'activation.json',{'tenant':'panse','mode':'shadow','legacy_switch':False,'enabled':True})
    with pytest.raises(ValueError,match='workspace_binding_required'):
        runtime.synchronize(root=tmp_path,source_factory=lambda **kw:pytest.fail('must not get credentials'))


def test_each_freshness_capture_opens_new_source_transaction(monkeypatch):
    sessions=[]
    class Source:
        rolled=False
        def __enter__(self):return self
        def __exit__(self,*args):pass
        def rollback(self):self.rolled=True
    def factory(**kwargs):
        item=Source();sessions.append(item);return item
    monkeypatch.setattr(runtime,'build_snapshot',lambda **kwargs: {'session':kwargs['db']})
    first=runtime.capture_live(as_of='2026-12-03',year=2026,session_factory=factory)
    second=runtime.capture_live(as_of='2026-12-03',year=2026,session_factory=factory)
    assert first['session'] is not second['session']
    assert len(sessions)==2 and all(s.rolled for s in sessions)


def test_source_failure_also_rolls_back(monkeypatch):
    class Source:
        rolled=False
        def __enter__(self):return self
        def __exit__(self,*args):pass
        def rollback(self):self.rolled=True
    source=Source()
    def fail(**kw):raise ValueError('bad source')
    monkeypatch.setattr(runtime,'build_snapshot',fail)
    with pytest.raises(ValueError):
        runtime.capture_live(as_of='2026-12-03',year=2026,session_factory=lambda **kw:source)
    assert source.rolled


def test_schedule_failure_is_local_redacted_and_does_not_use_legacy_session(tmp_path,monkeypatch):
    def fail():raise RuntimeError('https://secret.example/token=private')
    monkeypatch.setattr(runtime,'synchronize',fail)
    monkeypatch.setattr(runtime,'state_directory',lambda:tmp_path)
    result=runtime.scheduled_job(object())
    assert result['error_code']=='RuntimeError'
    assert 'private' not in (tmp_path/'latest-run.json').read_text(encoding='utf-8')
    assert result==json.loads((tmp_path/'latest-run.json').read_text(encoding='utf-8'))


def test_busy_schedule_never_removes_someone_elses_lock(monkeypatch):
    def busy():raise runtime.PipelineBusy('busy')
    monkeypatch.setattr(runtime,'synchronize',busy)
    assert runtime.scheduled_job()['state']=='already_running'


def test_returned_pipeline_failure_is_not_reported_as_success(monkeypatch):
    monkeypatch.setattr(runtime,'synchronize',lambda:{'state':'failed','error_code':'readback_failed'})
    assert runtime.scheduled_job()['_run_status']=='fail'
