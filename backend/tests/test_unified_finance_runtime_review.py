"""Independent runtime/poll counterexamples in temporary databases only."""
import copy
import ast
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.models.unified_finance import ShadowFinanceBase, UnifiedFinanceControl
from app.services import unified_finance_runtime as runtime
from app.services import unified_finance_store as store
from app.services import unified_finance_notes as notes
from app.services import unified_finance_triggers as triggers
from app.services.unified_finance_feishu import ShadowFeishu
from app.services.unified_finance_pipeline import _writer_lock
from tests.test_unified_finance_pipeline import Adapter, source
from tests.test_unified_finance_notes import prepare, snapshot as note_source


RULES = {"version": 1, "history_start_year": 2026, "rules": [
    {"id": "rent-original", "category": "房租", "amount_cents": 120000,
     "period": "yearly", "effective_from": "2026-01"}]}


@pytest.fixture()
def runtime_env(tmp_path, monkeypatch):
    root = tmp_path / "runtime"
    runtime.write_json(root / "activation.json", {
        "enabled": True, "tenant": "panse", "mode": "shadow", "legacy_switch": False, "year": 2026})
    runtime.write_json(root / "bootstrap.json", {
        "bases": {"finance": {"app_token": "local-only"}},
        "tables": {"t": {"app_token": "local-only", "table_id": "table-local"}}})
    engine = create_engine("sqlite:///" + (tmp_path / "shadow.sqlite").as_posix())
    ShadowFinanceBase.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, autoflush=False)
    opened = []

    class Credentials:
        def __init__(self, **kwargs):
            opened.append(self)
            self.rolled = False

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def get_bind(self):
            return SimpleNamespace(dialect=SimpleNamespace(name="sqlite"))

        def rollback(self):
            self.rolled = True

    from app import database
    monkeypatch.setattr(database, "SessionLocal", Credentials)
    monkeypatch.setattr(runtime, "state_directory", lambda: root)
    monkeypatch.setattr(runtime, "shadow_engine", lambda: engine)
    monkeypatch.setattr(triggers, "state_directory", lambda: root)
    monkeypatch.setattr(triggers, "_last_enqueue_error", None)
    yield SimpleNamespace(root=root, engine=engine, sessions=sessions, credentials=Credentials, opened=opened)
    engine.dispose()


def local_adapter(*, failure=False, different=False, effect=None, finalize=None):
    instances = []

    class RuntimeAdapter(Adapter):
        def __init__(self, credentials, **kwargs):
            super().__init__(failure=failure, different=different, effect=effect)
            self.state = kwargs["persistent_state"]
            instances.append(self)

        def prepare(self, **kwargs):
            self.prepared_batch_id = kwargs["batch"].id
            return super().prepare(**kwargs)

        def client(self, *args):
            return SimpleNamespace(state=self.state, notes_records=lambda key: [])

        def finalize_status(self, receipt):
            if finalize:
                finalize(receipt)

    return RuntimeAdapter, instances


def run_runtime(env, adapter, **kwargs):
    return runtime.synchronize(root=env.root, source_factory=env.credentials,
        shadow_factory=env.sessions, adapter_class=adapter, **kwargs)


def test_first_rules_are_persisted_and_reused_for_freshness_while_report_year_advances(runtime_env, monkeypatch):
    env = runtime_env
    calls = []

    def capture(**kwargs):
        calls.append(copy.deepcopy({k: v for k, v in kwargs.items() if k != "session_factory"}))
        raw = source()
        raw.update(as_of=kwargs["as_of"], year=kwargs["year"], months=["2027-01"], fixed_cost_rules=copy.deepcopy(RULES))
        # This fixture represents a fully read source with no stock. Omitted
        # inventory tables correctly block real runs and are not an empty book.
        from app.services.unified_finance_inventory import REQUIRED_TABLES
        raw['tables'] = {name: [] for name in REQUIRED_TABLES}
        return raw

    monkeypatch.setattr(runtime, "capture_live", capture)
    adapter, instances = local_adapter()
    result = run_runtime(env, adapter, as_of="2027-01-01")
    assert result["state"] == "published", result
    assert len(calls) == 2
    assert all(c["year"] == 2027 and c["financial_history_start_year"] == 2026 for c in calls)
    assert calls[0]["fixed_cost_rules"] is None
    assert calls[1]["fixed_cost_rules"] == RULES
    assert json.loads((env.root / "fixed-cost-rules.json").read_text(encoding="utf-8")) == RULES
    activation = json.loads((env.root / "activation.json").read_text(encoding="utf-8"))
    assert activation["year"] == activation["financial_history_start_year"] == 2026
    again = run_runtime(env, adapter, as_of="2027-01-01")
    assert again["batch_id"] == result["batch_id"]
    assert sum(item.executions for item in instances) == 1
    assert calls[-1]["fixed_cost_rules"] == RULES and calls[-1]["year"] == 2027


def seed_pending(env, revision=4, verified=1):
    with env.sessions() as db:
        db.add(UnifiedFinanceControl(key="publication", revision=revision, payload={}))
        db.add(UnifiedFinanceControl(key="note_verification", revision=verified, payload={"batch_id": 0}))
        db.commit()


@pytest.mark.parametrize("failure,different,change_source,expected", [
    (True, False, False, "failed"),
    (False, True, False, "verification_failed"),
    (False, False, True, "stale_source"),
])
def test_unverified_or_stale_run_never_clears_pending_note_revision(runtime_env, failure, different, change_source, expected):
    env = runtime_env
    seed_pending(env)
    state = {"gross": 10000}
    effect = (lambda: state.update(gross=11000)) if change_source else None
    adapter, _ = local_adapter(failure=failure, different=different, effect=effect)
    result = run_runtime(env, adapter, as_of="2026-12-03", capture=lambda: source(gross=state["gross"]))
    assert result["state"] == expected, result
    with env.sessions() as db:
        assert store.control(db, "note_verification").revision == 1
        assert store.control(db, "publication").revision == 4


def test_changed_fixed_rules_during_fresh_capture_fail_without_overwriting_frozen_rules(runtime_env, monkeypatch):
    env = runtime_env
    seed_pending(env)
    calls = []

    def capture(**kwargs):
        calls.append(kwargs)
        raw = source()
        rules = copy.deepcopy(RULES)
        if len(calls) > 1:
            rules["rules"][0]["amount_cents"] += 1
        raw["fixed_cost_rules"] = rules
        return raw

    monkeypatch.setattr(runtime, "capture_live", capture)
    adapter, _ = local_adapter()
    result = run_runtime(env, adapter, as_of="2026-12-03")
    assert result["state"] == "failed" and result["error_code"] == "fixed_cost_rule_version_changed_during_capture"
    assert json.loads((env.root / "fixed-cost-rules.json").read_text(encoding="utf-8")) == RULES
    with env.sessions() as db:
        assert store.control(db, "note_verification").revision == 1


@pytest.mark.parametrize("gap,expected", [(False, "published"), (True, "financial_blocked")])
def test_note_verification_advances_only_after_external_and_fresh_checks(runtime_env, gap, expected):
    env = runtime_env
    seed_pending(env)
    captures = []

    def capture():
        captures.append(True)
        with env.sessions() as db:
            assert store.control(db, "note_verification").revision == 1
        return source(gap=gap)

    def finalized(receipt):
        assert receipt["state"] == expected and len(captures) == 2
        with env.sessions() as db:
            assert store.control(db, "note_verification").revision == 1

    adapter, _ = local_adapter(finalize=finalized)
    result = run_runtime(env, adapter, as_of="2026-12-03", capture=capture)
    assert result["state"] == expected, result
    with env.sessions() as db:
        verified = store.control(db, "note_verification")
        assert verified.revision == 4 and verified.payload["batch_id"] == result["batch_id"]


def test_note_written_during_external_calculation_is_pulled_before_freshness_and_stays_pending(runtime_env, monkeypatch):
    env = runtime_env
    monkeypatch.setattr(notes.catalog, "get_catalog", lambda: {
        "tables": [{"table_key": "t", "dataset": "input_components"}], "support_tables": []})
    monkeypatch.setattr(notes.catalog, "can_write_note", lambda key: True)
    remote = {"note": "", "reads": 0}
    adapter, _ = local_adapter(effect=lambda: remote.update(note="AI软件订阅"))

    def client(self, *args):
        def records(key):
            remote["reads"] += 1
            return [{"record_id": "remote-row", "fields": {
                "记录编号": f"{self.prepared_batch_id}:input_components:reserve:1",
                "批次": str(self.prepared_batch_id), "你的备注": remote["note"]}}]
        return SimpleNamespace(state=self.state, notes_records=records)

    monkeypatch.setattr(adapter, "client", client)
    result = run_runtime(env, adapter, as_of="2026-12-03", capture=note_source)
    assert result["state"] == "stale_source", result
    assert remote["reads"] == 1
    with env.sessions() as db:
        assert store.control(db, "publication").revision == 1
        assert store.control(db, "note_verification") is None
        assert store.latest_notes(db, "input_components")["reserve:1"]["note"] == "AI软件订阅"


def setup_note_poll(env, monkeypatch):
    with env.sessions() as db:
        _, batch = prepare(db)
        batch_id = batch.id
    workspace = json.loads((env.root / "bootstrap.json").read_text(encoding="utf-8"))
    workspace["last_result_batch_id"] = batch_id
    runtime.write_json(env.root / "bootstrap.json", workspace)
    monkeypatch.setattr(notes.catalog, "get_catalog", lambda: {
        "tables": [{"table_key": "t", "dataset": "input_components"}], "support_tables": []})
    monkeypatch.setattr(notes.catalog, "can_write_note", lambda key: True)
    record = {"record_id": "r1", "fields": {
        "记录编号": f"{batch_id}:input_components:reserve:1", "批次": str(batch_id), "你的备注": "AI软件订阅"}}
    calls = []

    def request(self, method, path, **kwargs):
        calls.append((method, path, kwargs))
        return {"items": [copy.deepcopy(record)], "has_more": False}

    monkeypatch.setattr(ShadowFeishu, "request", request)
    return record, calls


def test_poll_reads_only_three_columns_and_unchanged_note_does_not_enqueue_twice(runtime_env, monkeypatch):
    env = runtime_env
    _, calls = setup_note_poll(env, monkeypatch)
    first = runtime.poll_feishu_notes_job()
    assert first["state"] == "queued" and first["changed"]
    before = triggers.status(env.root)
    second = runtime.poll_feishu_notes_job()
    assert not second["changed"]
    assert triggers.status(env.root)["revision"] == before["revision"] == 1
    assert len(calls) == 2
    for method, _, kwargs in calls:
        assert method == "GET"
        assert json.loads(kwargs["params"]["field_names"]) == ["记录编号", "批次", "你的备注"]


def test_poll_enqueue_failure_is_not_reported_as_queued_and_next_poll_recovers(runtime_env, monkeypatch):
    env = runtime_env
    setup_note_poll(env, monkeypatch)
    real_enqueue = triggers.mark_dirty
    with monkeypatch.context() as scoped:
        scoped.setattr(triggers, "mark_dirty", lambda *a, **k: {
            "state": "queue_unavailable", "error_code": "finance_trigger_queue_unavailable"})
        first = runtime.poll_feishu_notes_job()
    assert first["state"] == "failed", first
    with env.sessions() as db:
        assert store.control(db, "publication").revision == 1
        assert store.control(db, "note_verification") is None
    assert triggers.mark_dirty is real_enqueue
    recovered = runtime.poll_feishu_notes_job()
    assert recovered["state"] == "queued" and not recovered["changed"]
    assert triggers.status(env.root)["pending"] and triggers.status(env.root)["revision"] == 1


def test_poll_does_not_restart_a_failed_queue_for_the_same_pending_note(runtime_env, monkeypatch):
    env = runtime_env
    setup_note_poll(env, monkeypatch)
    runtime.poll_feishu_notes_job()
    now = triggers.status(env.root)["not_before"] + 1
    result = triggers.drain(root=env.root, now=now, runner=lambda **kwargs: {"state": "verification_failed"})
    assert result["queue"]["state"] == "needs_attention"
    before = triggers.status(env.root)
    assert not runtime.poll_feishu_notes_job()["changed"]
    after = triggers.status(env.root)
    assert after["revision"] == before["revision"] and after["state"] == "needs_attention"
    assert after["attempts"] == before["attempts"]


def test_bad_later_table_rolls_back_earlier_note_import_in_same_poll(runtime_env, monkeypatch):
    env = runtime_env
    record, calls = setup_note_poll(env, monkeypatch)
    workspace = json.loads((env.root / "bootstrap.json").read_text(encoding="utf-8"))
    workspace["tables"]["u"] = {"app_token": "local-only", "table_id": "table-u"}
    runtime.write_json(env.root / "bootstrap.json", workspace)
    monkeypatch.setattr(notes.catalog, "get_catalog", lambda: {"tables": [
        {"table_key": "t", "dataset": "input_components"},
        {"table_key": "u", "dataset": "input_components"}], "support_tables": []})

    def request(self, method, path, **kwargs):
        calls.append((method, path, kwargs))
        if "/table-u/" in path:
            return {"items": []}  # missing pagination metadata cannot confirm completeness
        return {"items": [copy.deepcopy(record)], "has_more": False}

    monkeypatch.setattr(ShadowFeishu, "request", request)
    result = runtime.poll_feishu_notes_job()
    assert result["state"] == "failed" and result["error_code"] == "notes_pagination_metadata_missing"
    assert len(calls) == 2
    with env.sessions() as db:
        publication = store.control(db, "publication")
        assert (publication.revision if publication else 0) == 0
        assert not store.latest_notes(db, "input_components")
    assert not triggers.status(env.root)["pending"]


@pytest.mark.parametrize("mode", ["disabled", "busy"])
def test_disabled_or_busy_poll_never_opens_credentials(runtime_env, mode):
    env = runtime_env
    if mode == "disabled":
        config = json.loads((env.root / "activation.json").read_text(encoding="utf-8"))
        config["enabled"] = False
        runtime.write_json(env.root / "activation.json", config)
        assert runtime.poll_feishu_notes_job()["state"] == "disabled"
    else:
        with _writer_lock(env.root / "bootstrap.lock"):
            assert runtime.poll_feishu_notes_job()["state"] == "already_running"
    assert not env.opened


def test_note_reader_reads_every_page_and_keeps_explicit_empty_notes():
    client = ShadowFeishu(None, {"tables": {"t": {"app_token": "local", "table_id": "t"}}}, lambda value: None)
    pages = [
        {"has_more": True, "page_token": "second", "items": [
            {"record_id": "r1", "fields": {"你的备注": "AI软件订阅"}}]},
        {"has_more": False, "items": [{"record_id": "r2", "fields": {"你的备注": ""}}]},
    ]
    calls = []

    def request(method, path, **kwargs):
        calls.append(kwargs["params"])
        return pages.pop(0)

    client.request = request
    records = client.notes_records("t")
    assert [r["record_id"] for r in records] == ["r1", "r2"]
    assert records[1]["fields"]["你的备注"] == ""
    assert calls[1]["page_token"] == "second"
    assert all(json.loads(c["field_names"]) == ["记录编号", "批次", "你的备注"] for c in calls)


@pytest.mark.parametrize("second", [
    {"has_more": True, "page_token": "next", "items": [{"record_id": "r2", "fields": {}}]},
    {"has_more": False, "items": [{"record_id": "r1", "fields": {}}]},
    {"items": []},
])
def test_note_reader_rejects_incomplete_or_duplicate_pages(second):
    client = ShadowFeishu(None, {"tables": {"t": {"app_token": "local", "table_id": "t"}}}, lambda value: None)
    pages = [{"has_more": True, "page_token": "next", "items": [{"record_id": "r1", "fields": {}}]}, second]
    client.request = lambda *a, **k: pages.pop(0)
    with pytest.raises(ValueError, match="notes_pagination"):
        client.notes_records("t")


def test_note_reader_rejects_terminal_page_when_reported_total_is_not_covered():
    client = ShadowFeishu(None, {"tables": {"t": {"app_token": "local", "table_id": "t"}}}, lambda value: None)
    client.request = lambda *a, **k: {"has_more": False, "total": 2,
        "items": [{"record_id": "r1", "fields": {"你的备注": "AI软件订阅"}}]}
    with pytest.raises(ValueError, match="notes_pagination"):
        client.notes_records("t")


def test_status_failure_after_publication_keeps_pending_and_recovers_without_rewriting(runtime_env):
    env = runtime_env
    seed_pending(env)
    fail = {"enabled": True}

    def finalize(receipt):
        if fail["enabled"]:
            raise TimeoutError("status_create_unknown")

    adapter, instances = local_adapter(finalize=finalize)
    with pytest.raises(TimeoutError, match="status_create_unknown"):
        run_runtime(env, adapter, as_of="2026-12-03", capture=source)
    with env.sessions() as db:
        assert store.control(db, "publication").payload["batch_id"]
        assert store.control(db, "note_verification").revision == 1
    fail["enabled"] = False
    recovered = run_runtime(env, adapter, as_of="2026-12-03", capture=source)
    assert recovered["state"] == "published"
    assert sum(item.executions for item in instances) == 1
    with env.sessions() as db:
        assert store.control(db, "note_verification").revision == 4


def test_daily_then_dirty_drain_reuses_verified_batch_without_external_rewrite(runtime_env):
    env = runtime_env
    triggers.mark_dirty("orders", root=env.root)
    adapter, instances = local_adapter()
    first = run_runtime(env, adapter, as_of="2026-12-03", capture=source)
    assert first["state"] == "published"
    queued = triggers.status(env.root)
    assert queued["pending"]
    result = triggers.drain(root=env.root, now=queued["not_before"] + 1,
        runner=lambda **kwargs: run_runtime(env, adapter, as_of="2026-12-03", capture=source))
    assert result["state"] == "published" and result["batch_id"] == first["batch_id"]
    assert not result["queue"]["pending"] and result["queue"]["completed_revision"] == queued["revision"]
    assert sum(item.executions for item in instances) == 1


def test_overlapping_poll_and_daily_do_no_work_and_new_source_revision_survives_drain(runtime_env):
    env = runtime_env
    state = {"gross": 10000, "overlap_tested": False}
    triggers.mark_dirty("orders", root=env.root)

    def during_external():
        if state["overlap_tested"]:
            return
        state["overlap_tested"] = True
        opened = len(env.opened)
        assert runtime.poll_feishu_notes_job()["state"] == "already_running"
        with pytest.raises(runtime.PipelineBusy):
            run_runtime(env, adapter, as_of="2026-12-03", capture=lambda: source(gross=state["gross"]))
        assert len(env.opened) == opened
        state["gross"] = 11000
        triggers.mark_dirty("orders", root=env.root)

    adapter, instances = local_adapter(effect=during_external)
    runner = lambda **kwargs: run_runtime(env, adapter, as_of="2026-12-03", capture=lambda: source(gross=state["gross"]))
    first = triggers.drain(root=env.root, now=triggers.status(env.root)["not_before"] + 1, runner=runner)
    assert first["state"] == "stale_source"
    assert first["queue"]["revision"] == 2 and first["queue"]["completed_revision"] == 0
    assert first["queue"]["pending"] and first["queue"]["attempts"] == 0
    second = triggers.drain(root=env.root, now=first["queue"]["not_before"] + 1, runner=runner)
    assert second["state"] == "published" and second["queue"]["completed_revision"] == 2
    assert not second["queue"]["pending"]
    assert sum(item.executions for item in instances) == 2


def test_new_note_after_publication_is_not_acknowledged_by_older_batch(runtime_env):
    env = runtime_env
    seed_pending(env)
    triggers.mark_dirty("erp_note", root=env.root)
    inserted = {"done": False}

    def after_publish(receipt):
        if inserted["done"]:
            return
        inserted["done"] = True
        with env.sessions() as db:
            assert store.bump_note_revision(db) == 5
            db.commit()
        triggers.mark_dirty("erp_note", root=env.root)

    adapter, _ = local_adapter(finalize=after_publish)
    receipt = triggers.drain(root=env.root, now=triggers.status(env.root)["not_before"] + 1,
        runner=lambda **kwargs: run_runtime(env, adapter, as_of="2026-12-03", capture=source))
    assert receipt["state"] == "published"
    assert receipt["queue"]["revision"] == 2 and receipt["queue"]["completed_revision"] == 1
    assert receipt["queue"]["pending"]
    with env.sessions() as db:
        assert store.control(db, "publication").revision == 5
        assert store.control(db, "note_verification").revision == 4


def test_daily_job_clears_exhausted_queue_after_real_runtime_verification(runtime_env, monkeypatch):
    env = runtime_env
    triggers.mark_dirty("orders", root=env.root)
    triggers._edit(env.root, lambda value: value.update(
        state="needs_attention", attempts=triggers.MAX_ATTEMPTS, not_before=None, error_code="old_failure"))
    actual_synchronize = runtime.synchronize

    def during_daily():
        before = len(env.opened)
        assert triggers.drain_job()["state"] == "already_running"
        assert runtime.poll_feishu_notes_job()["state"] == "already_running"
        assert len(env.opened) == before

    adapter, instances = local_adapter(effect=during_daily)
    monkeypatch.setattr(runtime, "synchronize", lambda **kwargs: actual_synchronize(
        root=env.root, source_factory=env.credentials, shadow_factory=env.sessions,
        adapter_class=adapter, as_of="2026-12-03", capture=source))
    result = triggers.daily_job(object())
    assert result["state"] == "published", result
    assert result["queue"]["completed_revision"] == result["queue"]["revision"] == 1
    assert not result["queue"]["pending"] and result["queue"]["attempts"] == 0
    assert result["queue"]["error_code"] is None
    assert sum(item.executions for item in instances) == 1


def test_daily_job_failure_keeps_exhausted_queue_and_note_pending(runtime_env, monkeypatch):
    env = runtime_env
    seed_pending(env)
    triggers.mark_dirty("erp_note", root=env.root)
    triggers._edit(env.root, lambda value: value.update(
        state="needs_attention", attempts=triggers.MAX_ATTEMPTS, not_before=None))
    actual_synchronize = runtime.synchronize
    adapter, _ = local_adapter(different=True)
    monkeypatch.setattr(runtime, "synchronize", lambda **kwargs: actual_synchronize(
        root=env.root, source_factory=env.credentials, shadow_factory=env.sessions,
        adapter_class=adapter, as_of="2026-12-03", capture=source))
    result = triggers.daily_job()
    assert result["state"] == "verification_failed" and result["_run_status"] == "fail"
    assert result["queue"]["pending"] and result["queue"]["completed_revision"] == 0
    assert result["queue"]["attempts"] == triggers.MAX_ATTEMPTS
    with env.sessions() as db:
        assert store.control(db, "note_verification").revision == 1


def test_daily_failure_from_empty_queue_remains_pending_for_bounded_retry(runtime_env, monkeypatch):
    env = runtime_env
    assert not triggers.status(env.root)["pending"]
    actual_synchronize = runtime.synchronize
    adapter, _ = local_adapter(failure=True)
    monkeypatch.setattr(runtime, "synchronize", lambda **kwargs: actual_synchronize(
        root=env.root, source_factory=env.credentials, shadow_factory=env.sessions,
        adapter_class=adapter, as_of="2026-12-03", capture=source))
    result = triggers.daily_job()
    assert result["state"] == "failed"
    assert result["queue"]["state"] == "retry_wait"
    assert result["queue"]["pending"], "a failed daily run must retain a revision that the ordinary drain can retry"


def test_scheduler_binds_daily_to_same_queue_owner_and_keeps_poll_cadence():
    # Inspect registration without starting jobs, reading credentials, or importing
    # unrelated scheduler business callbacks in this independent review.
    path = Path(runtime.__file__).with_name("scheduler.py")
    module = ast.parse(path.read_text(encoding="utf-8-sig"))
    registration = next(node for node in module.body
        if isinstance(node, ast.FunctionDef) and node.name == "_register_default_jobs")
    imports = {}
    jobs = {}
    for node in registration.body:
        if isinstance(node, ast.ImportFrom):
            for name in node.names:
                imports[name.asname or name.name] = (node.module, name.name)
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
            call = node.value
            if isinstance(call.func, ast.Name) and call.func.id == "register_job" and call.args:
                if isinstance(call.args[0], ast.Constant) and str(call.args[0].value).startswith("unified_finance_"):
                    jobs[call.args[0].value] = (imports[call.args[2].id],
                        {item.arg: ast.literal_eval(item.value) for item in call.keywords})
    assert jobs["unified_finance_daily"] == (
        ("app.services.unified_finance_triggers", "daily_job"), {"cron": {"hour": 22, "minute": 25}})
    assert jobs["unified_finance_dirty"] == (
        ("app.services.unified_finance_triggers", "drain_job"), {"interval_minutes": 1})
    assert jobs["unified_finance_notes_poll"] == (
        ("app.services.unified_finance_runtime", "poll_feishu_notes_job"), {"interval_minutes": 15})
