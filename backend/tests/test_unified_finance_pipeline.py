import copy

import pytest
from sqlalchemy import create_engine, text

from app.cli.unified_finance import open_shadow_database
from app.services import unified_finance_store as store
from app.services.unified_finance_pipeline import (
    PipelineBusy, _writer_lock, canonical_snapshot, financial_freshness_identity,
    run_daily_shadow, run_shadow, run_status,
)


def source(*, gross=10000, observed_at="2026-12-03T10:00:00", gap=False):
    return {"batch_id": "case", "as_of": "2026-12-03", "months": ["2026-12"],
            "source_version": f"source-{gross}", "formula_version": "unified-finance-v1",
            "observed_at": observed_at,
            "normalized": {"orders": [{"id": "o1", "month": "2026-12", "gross_cents": gross}],
                           "receivables": [{"id": "r1", "order_id": "o1", "received_cents": gross,
                                            "settlement_fee_cents": 0, "evidence": "official-settlement"}],
                           "gaps": [{"id": "g1", "message": "缺凭证"}] if gap else []}}


class Adapter:
    def __init__(self, *, failure=False, different=False, effect=None):
        self.failure = failure
        self.different = different
        self.effect = effect
        self.executions = 0
        self.preparations = 0

    def prepare(self, **kwargs):
        self.preparations += 1
        state = kwargs["state"]
        state["prepared"] = True
        kwargs["checkpoint"](state)
        return {key: "expected-" + key for key in
                ("formula_hash", "input_set_hash", "formula_set_hash", "sealed_set_hash")}

    def execute(self, **kwargs):
        self.executions += 1
        state = kwargs["state"]
        state["write_attempted"] = True
        kwargs["checkpoint"](state)
        if self.failure:
            raise TimeoutError("external_create_unknown")
        if self.effect:
            self.effect()
        batch = kwargs["batch"]
        return {**batch.source_manifest["external_contract"],
                "state": "failed" if self.different else "passed",
                "difference_count": 1 if self.different else 0,
                "differences": [{"field": "cost", "expected": 1, "observed": 2}] if self.different else [],
                "source_hash": batch.source_manifest["fingerprint"], "result_set_hash": batch.result_hash}


def run(db, tmp_path, **kwargs):
    return run_shadow(db, lock_path=tmp_path / "writer.lock", **kwargs)


def test_preview_is_durable_and_never_switches_pointer(finance_db_session, tmp_path):
    receipt = run(finance_db_session, tmp_path, capture=source, run_key="preview")
    assert receipt["state"] == "preview_ready"
    assert run_status(finance_db_session, "preview")["batch_id"] == receipt["batch_id"]
    assert store.control(finance_db_session, "publication").payload == {}


def test_full_valid_pipeline_publishes_only_shadow_pointer(finance_db_session, tmp_path):
    adapter = Adapter()
    receipt = run(finance_db_session, tmp_path, capture=source, adapter=adapter, run_key="full", publish=True)
    assert receipt["state"] == "published", receipt
    assert receipt["production_unchanged"]
    pointer = store.control(finance_db_session, "publication").payload
    assert pointer["batch_id"] == receipt["batch_id"]
    assert pointer["mode"] == "shadow"
    repeated = run(finance_db_session, tmp_path, capture=source, adapter=adapter, run_key="full", publish=True)
    assert repeated["already_completed"]
    assert adapter.executions == 1


def test_new_run_same_published_snapshot_does_not_repeat_external_writes(finance_db_session, tmp_path):
    adapter = Adapter()
    first = run(finance_db_session, tmp_path, capture=source, adapter=adapter, run_key="first", publish=True)
    second = run(finance_db_session, tmp_path, capture=source, adapter=adapter, run_key="second", publish=True)
    assert second["state"] == "published"
    assert first["batch_id"] == second["batch_id"]
    assert adapter.executions == 1


def test_changed_source_before_publish_keeps_previous_pointer(finance_db_session, tmp_path):
    state = {"gross": 10000}
    adapter = Adapter(effect=lambda: state.update(gross=11000))
    receipt = run(finance_db_session, tmp_path, capture=lambda: source(gross=state["gross"]),
                  adapter=adapter, run_key="stale", publish=True)
    assert receipt["state"] == "stale_source"
    assert store.control(finance_db_session, "publication").payload == {}


def test_changed_notes_after_external_calculation_require_new_batch(finance_db_session, tmp_path):
    def note():
        store.add_note(finance_db_session, table_key="orders", row_id="o1", note="费用另有凭证",
                       expected_revision=0, author="tester")
        finance_db_session.commit()
    receipt = run(finance_db_session, tmp_path, capture=source, adapter=Adapter(effect=note), run_key="notes", publish=True)
    assert receipt["state"] == "stale_source"
    assert store.control(finance_db_session, "publication").payload == {}


def test_only_capture_timestamp_can_change_without_making_source_stale(finance_db_session, tmp_path):
    calls = []
    def capture():
        calls.append(True)
        return source(observed_at=f"2026-12-03T10:00:0{len(calls)}")
    receipt = run(finance_db_session, tmp_path, capture=capture, adapter=Adapter(), run_key="clock", publish=True)
    assert receipt["state"] == "published", receipt
    assert len(calls) == 2
    earlier = source()
    later = copy.deepcopy(earlier); later["as_of"] = "2026-12-04"
    assert canonical_snapshot(earlier, 0) != canonical_snapshot(later, 0)


def test_canonical_and_freshness_share_readonly_facts_without_changing_raw():
    raw = source()
    raw["capture_started_at"] = "start"
    raw["capture_finished_at"] = "finish"
    raw["tables"] = {"orders": [{"id": 1, "amount": 100}]}
    raw["source_datasets"] = {"original_receipts": [{"id": "receipt:1"}]}
    raw["settings"] = {"fixed_cost": 100}
    before = copy.deepcopy(raw)

    canonical = canonical_snapshot(raw, 7)
    identity = financial_freshness_identity(canonical)

    assert raw == before
    assert canonical is not raw and canonical["note_revision"] == 7
    assert not {"observed_at", "capture_started_at", "capture_finished_at"} & canonical.keys()
    for key in ("normalized", "tables", "source_datasets"):
        assert canonical[key] is raw[key]
    assert identity["normalized"] is raw["normalized"]
    assert identity["financial_tables"]["orders"] is raw["tables"]["orders"]
    assert identity["settings"] is raw["settings"]


def test_formula_difference_preserves_exact_failure_and_never_publishes(finance_db_session, tmp_path):
    receipt = run(finance_db_session, tmp_path, capture=source, adapter=Adapter(different=True), run_key="diff", publish=True)
    assert receipt["state"] == "verification_failed"
    assert receipt["verification"]["difference_count"] == 1
    assert receipt["verification"]["differences"][0]["observed"] == 2
    assert store.control(finance_db_session, "publication").payload == {}
    from app.models.unified_finance import UnifiedFinanceBatch
    assert finance_db_session.get(UnifiedFinanceBatch,receipt['batch_id']).verified_at is None


def test_unknown_external_write_checkpoint_survives_failure_and_resume(finance_db_session, tmp_path):
    adapter = Adapter(failure=True)
    failed = run(finance_db_session, tmp_path, capture=source, adapter=adapter, run_key="unknown")
    assert failed["state"] == "failed"
    assert failed["error_code"] == "external_create_unknown"
    assert run_status(finance_db_session, "unknown")["external"]["write_attempted"]
    adapter.failure = False
    completed = run(finance_db_session, tmp_path, capture=source, adapter=adapter, run_key="unknown")
    assert completed["state"] == "verified_preview"
    assert completed["external"]["write_attempted"]
    from app.models.unified_finance import UnifiedFinanceBatch
    assert finance_db_session.get(UnifiedFinanceBatch,completed['batch_id']).verified_at is not None


def test_resume_with_changed_source_does_no_external_calls(finance_db_session, tmp_path):
    adapter = Adapter(failure=True)
    run(finance_db_session, tmp_path, capture=source, adapter=adapter, run_key="resume")
    adapter.failure = False
    receipt = run(finance_db_session, tmp_path, capture=lambda: source(gross=9000), adapter=adapter, run_key="resume")
    assert receipt["state"] == "stale_source"
    assert adapter.executions == 1


def test_financial_gap_can_be_reviewed_but_not_published(finance_db_session, tmp_path):
    receipt = run(finance_db_session, tmp_path, capture=lambda: source(gap=True), adapter=Adapter(), run_key="gap", publish=True)
    assert receipt["state"] == "financial_blocked"
    assert not receipt["published"]
    assert receipt["blocking_count"] == 1
    assert store.control(finance_db_session, "publication").payload == {}
    from app.models.unified_finance import UnifiedFinanceBatch
    batch=finance_db_session.get(UnifiedFinanceBatch,receipt['batch_id'])
    assert batch.verified_at is not None and batch.status=='draft'
    assert batch.verification['state']=='financial_blocked' and batch.verification['difference_count']==0


def test_daily_repeat_has_same_run_and_no_replay_after_publication(finance_db_session, tmp_path):
    adapter = Adapter()
    kwargs = dict(capture=source, adapter=adapter, as_of="2026-12-03", publish=True, lock_path=tmp_path / "daily.lock")
    first = run_daily_shadow(finance_db_session, **kwargs)
    second = run_daily_shadow(finance_db_session, **kwargs)
    assert first["run_key"] == second["run_key"]
    assert adapter.executions == 1


def test_os_lock_prevents_concurrent_shadow_writers(tmp_path):
    path = tmp_path / "exclusive.lock"
    with _writer_lock(path):
        with pytest.raises(PipelineBusy):
            with _writer_lock(path):
                pass
    with _writer_lock(path):
        pass


def test_cli_refuses_existing_business_database(tmp_path):
    path = tmp_path / "business.sqlite"
    engine = create_engine("sqlite:///" + path.as_posix())
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE orders (id INTEGER PRIMARY KEY)"))
    engine.dispose()
    with pytest.raises(ValueError, match="non_shadow"):
        open_shadow_database(str(path))


def test_pipeline_refuses_to_commit_unrelated_pending_changes(finance_db_session, tmp_path):
    from app.models.unified_finance import UnifiedFinanceControl
    finance_db_session.add(UnifiedFinanceControl(key="other", revision=0, payload={}))
    with pytest.raises(ValueError, match="clean_session"):
        run(finance_db_session, tmp_path, capture=source)


def test_nonfinancial_task_counts_can_change_during_formula_sync(finance_db_session, tmp_path):
    calls = []
    def capture():
        calls.append(True)
        value = source()
        value.update(source_version=f"all-{len(calls)}", batch_id=f"sample-{len(calls)}",
            financial_source_version="money-1", tables={"orders": [{"paid_amount": "100"}],
            "automation_task_runs": [{"id": i} for i in range(len(calls))]}, settings=[])
        return value
    receipt = run(finance_db_session, tmp_path, capture=capture, adapter=Adapter(), run_key="tasks", publish=True)
    assert receipt["state"] == "published", receipt


@pytest.mark.parametrize("change", ["financial_table", "settings", "financial_fingerprint"])
def test_financial_raw_changes_block_even_if_normalizer_result_unchanged(finance_db_session, tmp_path, change):
    calls = []
    def capture():
        calls.append(True)
        value = source()
        value.update(financial_source_version="money-1", tables={"orders": [{"paid_amount": "100"}]}, settings=[])
        if len(calls) > 1:
            if change == "financial_table": value["tables"]["orders"][0]["paid_amount"] = "101"
            if change == "settings": value["settings"] = [{"key": "fin_tax_rate", "value": "0.01"}]
            if change == "financial_fingerprint": value["financial_source_version"] = "money-2"
        return value
    receipt = run(finance_db_session, tmp_path, capture=capture, adapter=Adapter(), run_key="money", publish=True)
    assert receipt["state"] == "stale_source", receipt


def test_daily_changed_implementation_creates_new_run_and_batch_even_same_answers(finance_db_session, tmp_path, monkeypatch):
    from app.services import unified_finance_pipeline as pipeline
    implementation = {"hash": "code-1"}
    monkeypatch.setattr(pipeline, "implementation_fingerprint", lambda: implementation["hash"])
    adapter = Adapter()
    kwargs = dict(capture=source, adapter=adapter, as_of="2026-12-03", publish=True, lock_path=tmp_path/"daily.lock")
    first = run_daily_shadow(finance_db_session, **kwargs)
    implementation["hash"] = "code-2"
    second = run_daily_shadow(finance_db_session, **kwargs)
    third = run_daily_shadow(finance_db_session, **kwargs)
    assert first["run_key"] != second["run_key"] and first["batch_id"] != second["batch_id"]
    assert second["run_key"] == third["run_key"] and adapter.executions == 2


def test_implementation_changed_during_external_sync_cannot_publish(finance_db_session, tmp_path, monkeypatch):
    from app.services import unified_finance_pipeline as pipeline
    implementation = {"hash": "code-1"}
    monkeypatch.setattr(pipeline, "implementation_fingerprint", lambda: implementation["hash"])
    receipt = run(finance_db_session, tmp_path, capture=source,
        adapter=Adapter(effect=lambda: implementation.update(hash="code-2")),run_key="code-change",publish=True)
    assert receipt["state"] == "stale_formula" and not receipt["published"]


def test_implementation_identity_reads_file_content_not_only_version_constant(monkeypatch):
    from pathlib import Path
    from app.services import unified_finance_pipeline as pipeline
    original = Path.read_bytes
    before = pipeline.implementation_fingerprint()
    def changed(path):
        content = original(path)
        return content+b"\n# deployment-content-change" if path.name=="unified_finance_engine.py" else content
    monkeypatch.setattr(Path, "read_bytes", changed)
    assert pipeline.implementation_fingerprint() != before


def test_report_scope_change_blocks_even_when_both_future_year_profit_sets_are_empty(finance_db_session,tmp_path):
    selected={'year':2028}
    def capture():
        value=source();value.update(year=selected['year'],months=[],scope={'profit_year':selected['year']})
        return value
    receipt=run(finance_db_session,tmp_path,capture=capture,
        adapter=Adapter(effect=lambda:selected.update(year=2029)),run_key='report-scope',publish=True)
    assert receipt['state']=='stale_source' and not receipt['published']
