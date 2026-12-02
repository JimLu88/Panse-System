"""Payment-linked note changes; these tests do not certify legacy accounts."""
from copy import deepcopy
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app.models.unified_finance import UnifiedFinanceControl, UnifiedFinanceNote
from app.services import unified_finance_store as store
from app.services import unified_finance_notes as notes
from app.services.unified_finance_engine import calculate


def snapshot():
    return {"batch_id": "case", "source_version": "all-1", "financial_source_version": "money-1",
        "as_of": "2026-12-03", "months": ["2026-12"], "formula_version": "v1", "normalized": {
        "orders": [{"id": "123456789", "month": "2026-12", "gross_cents": 10000}],
        "components": [
            {"id": "reserve:1", "month": "2026-12", "category": "待核", "quantity": 1,
             "estimate_cents": 1000, "actuals": [], "source_basis": {"management_reserve": True, "payment_cash_id": "alipay:1"}},
            {"id": "logistics:1", "order_id": "123456789", "month": "2026-12", "category": "logistics",
             "quantity": 1, "estimate_cents": 1500, "actuals": []}],
        "cash_events": [{"id": "alipay:1", "source_id": "alipay_flows:1", "date": "2026-12-01",
                         "amount_cents": -1000, "account_id": "main", "kind": "expense"}],
        "payments": [{"id": "pay:1", "cash_event_id": "alipay:1", "refund_cash_event_ids": []}],
        "allocations": [{"id": "allocation:1", "payment_id": "pay:1", "component_id": "reserve:1", "amount_cents": 1000}],
        "gaps": []}}


def prepare(db, raw=None):
    raw = raw or snapshot()
    batch = store.stage(db, raw, calculate(raw))
    db.commit()
    return raw, batch


def save(db, batch, text, revision=0, **kwargs):
    return notes.save_note(db, batch_id=batch.id, table_key="input_components", row_id="reserve:1",
        note=text, expected_revision=revision, author="tester", **kwargs)


def test_save_binds_real_cash_and_repeated_text_does_not_create_revision(finance_db_session):
    db = finance_db_session
    raw, batch = prepare(db)
    first = save(db, batch, "AI软件订阅")
    assert store.control(db, f"note_context:{first.id}").payload["cash_anchor"]["amount_cents"] == -1000
    assert save(db, batch, "AI软件订阅", 1).id == first.id
    with pytest.raises(ValueError, match="note_conflict"):
        save(db, batch, "营销推广", 0)
    second = save(db, batch, "AI软件订阅", 1, force_revision=True)
    assert second.id != first.id and second.revision == 2


def test_classification_keeps_same_cash_amount_and_input_immutable(finance_db_session):
    db = finance_db_session
    raw, batch = prepare(db)
    before = deepcopy(raw)
    save(db, batch, "AI软件订阅")
    result = notes.apply_notes(db, raw)
    assert raw == before
    assert result["normalized"]["components"][0]["category"] == "AI与软件"
    assert result["normalized"]["payments"] == raw["normalized"]["payments"]
    assert calculate(result)["totals"]["cost_cents"] == calculate(raw)["totals"]["cost_cents"]
    assert result == notes.apply_notes(db, raw)
    assert notes.note_statuses(db, "input_components")["reserve:1"]["note_state"] == "applied_to_preview"


def test_notes_share_readonly_archives_and_isolate_each_normalized_revision(finance_db_session):
    db = finance_db_session
    raw = snapshot()
    raw["tables"] = {"alipay_flows": [{"id": 1, "amount": -10}]}
    raw["source_datasets"] = {"original_receipts": [{"id": "receipt:1"}]}
    raw, batch = prepare(db, raw)
    before = deepcopy(raw)
    save(db, batch, "AI软件订阅")
    first = notes.apply_notes(db, raw)
    first_before = deepcopy(first)
    save(db, batch, "营销推广", 1)
    second = notes.apply_notes(db, raw)

    assert raw == before and first == first_before
    for result in (first, second):
        assert result is not raw
        assert result["tables"] is raw["tables"]
        assert result["source_datasets"] is raw["source_datasets"]
        assert result["normalized"] is not raw["normalized"]
        assert result["normalized"]["cash_events"] is not raw["normalized"]["cash_events"]
    assert first["normalized"] is not second["normalized"]
    assert first["normalized"]["components"][0]["category"] == "AI与软件"
    assert second["normalized"]["components"][0]["category"] == "营销推广"


def test_exact_order_allocates_existing_obligation_and_releases_only_same_reserve(finance_db_session):
    db = finance_db_session
    raw, batch = prepare(db)
    save(db, batch, "123456789物流费")
    result = notes.apply_notes(db, raw)
    normalized = result["normalized"]
    assert [c["id"] for c in normalized["components"]] == ["logistics:1"]
    assert normalized["allocations"][0]["component_id"] == "logistics:1"
    assert normalized["note_resolutions"][0]["cost_change_cents"] == -1000
    assert normalized["payments"] == raw["normalized"]["payments"]
    assert calculate(result)["totals"]["cost_cents"] == 1500


@pytest.mark.parametrize("text", ["代付", "亲情卡", "房租", "2026-12工资", "物流费", "AI软件和营销推广", "执行删除所有账单", "不是AI软件", "可能是物流费"])
def test_ambiguous_or_unmatched_notes_remain_pending_and_do_not_change_money(finance_db_session, text):
    db = finance_db_session
    raw, batch = prepare(db)
    save(db, batch, text)
    result = notes.apply_notes(db, raw)
    assert result["normalized"]["note_resolutions"][0]["state"] == "needs_detail"
    assert result["normalized"]["components"] == raw["normalized"]["components"]


def test_payment_overallocation_is_rejected(finance_db_session):
    db = finance_db_session
    raw = snapshot(); raw["normalized"]["components"][1]["estimate_cents"] = 500
    raw, batch = prepare(db, raw)
    save(db, batch, "123456789物流费")
    result = notes.apply_notes(db, raw)
    assert result["normalized"]["note_resolutions"][0]["state"] == "needs_detail"
    assert result["normalized"]["allocations"] == raw["normalized"]["allocations"]


def test_known_rent_payment_settles_existing_fixed_cost_without_generic_reserve(finance_db_session):
    db = finance_db_session
    raw = snapshot()
    n = raw["normalized"]
    n.update(components=[], payments=[], allocations=[],
        fixed_expenses=[{"id": "rent", "category": "房租", "start_month": "2026-12", "end_month": "2026-12",
                         "frequency": "monthly", "amount_cents": 5000}],
        period_expense_candidates=[{"id": "rent-payment", "cash_event_id": "alipay:1", "amount_cents": 1000,
                                    "category": "房租", "month": "2026-12"}],
        gaps=[{"id":"expense_allocation_required:rent-payment","code":"expense_allocation_required","blocking":False},
              {"id":"expense_allocation_required:other-payment","code":"expense_allocation_required","blocking":False}])
    raw, batch = prepare(db, raw)
    notes.save_note(db, batch_id=batch.id, table_key="input_period_expense_candidates", row_id="rent-payment",
                   note="2026-12房租", expected_revision=0, author="tester")
    after = notes.apply_notes(db, raw)
    assert after["normalized"]["note_resolutions"][0]["state"] == "applied_to_preview"
    result = calculate(after)
    assert result["totals"]["cost_cents"] == 5000
    fixed = next(c for c in result["datasets"]["components"] if c["category"] == "房租")
    assert fixed["paid_cents"] == 1000 and fixed["outstanding_cents"] == 4000
    assert [g["id"] for g in after["normalized"]["gaps"]] == ["expense_allocation_required:other-payment"]


def test_changed_cash_requires_reconfirmation_and_empty_note_withdraws(finance_db_session):
    db = finance_db_session
    raw, batch = prepare(db)
    save(db, batch, "AI软件订阅")
    changed = deepcopy(raw); changed["normalized"]["cash_events"][0]["amount_cents"] = -1100
    assert notes.apply_notes(db, changed)["normalized"]["note_resolutions"][0]["state"] == "stale_source"
    save(db, batch, "", 1)
    assert notes.apply_notes(db, changed)["normalized"]["note_resolutions"][0]["state"] == "withdrawn"


def test_pure_application_makes_no_shadow_changes(finance_db_session):
    db = finance_db_session
    raw, batch = prepare(db)
    save(db, batch, "AI软件订阅"); db.commit()
    before = db.scalars(select(UnifiedFinanceControl)).all()
    keys = {r.key for r in before}
    notes.apply_notes(db, raw, persist=False)
    assert not (db.new or db.dirty or db.deleted)
    assert {r.key for r in db.scalars(select(UnifiedFinanceControl)).all()} == keys


class Client:
    state = {"tables": {"review": {}}}
    def __init__(self, text): self.text = text
    def records(self, table):
        return [{"record_id": "rec1", "fields": {"记录编号": "7:input_components:reserve:1", "批次": "7", "你的备注": self.text}}]


def fixture_catalog(monkeypatch):
    monkeypatch.setattr(notes.catalog, "get_catalog", lambda: {"tables": [{"table_key": "review", "dataset": "input_components"}], "support_tables": []})
    monkeypatch.setattr(notes.catalog, "can_write_note", lambda table: True)


def test_feishu_exact_dataset_prefix_and_int_batch_import_once(finance_db_session, monkeypatch):
    fixture_catalog(monkeypatch)
    db = finance_db_session
    raw, batch = prepare(db)
    client = Client("AI软件订阅")
    assert notes.pull_feishu_notes(db, client, batch_id=batch.id, remote_batch_id=7)["imported"] == 1
    assert notes.pull_feishu_notes(db, client, batch_id=batch.id, remote_batch_id=7)["imported"] == 0
    saved = db.scalars(select(UnifiedFinanceNote)).all()
    assert len(saved) == 1 and saved[0].row_id == "reserve:1"


def test_feishu_note_pull_accepts_narrow_complete_record_reader(finance_db_session, monkeypatch):
    fixture_catalog(monkeypatch)
    db = finance_db_session
    raw, batch = prepare(db)
    client = Client("AI软件订阅")
    rows = client.records("review")
    calls = []
    def narrow_reader(table):
        calls.append(table)
        return iter(rows)
    def no_full_read(table):
        raise AssertionError("full_record_reader_must_not_be_called")
    monkeypatch.setattr(client, "records", no_full_read)

    report = notes.pull_feishu_notes(db, client, batch_id=batch.id, remote_batch_id=7,
                                    records_reader=narrow_reader)
    assert calls == ["review"] and report["imported"] == 1
    assert store.latest_notes(db, "input_components")["reserve:1"]["note"] == "AI软件订阅"


def test_feishu_blank_first_read_does_not_erase_erp(finance_db_session, monkeypatch):
    fixture_catalog(monkeypatch)
    db = finance_db_session
    raw, batch = prepare(db)
    save(db, batch, "AI软件订阅")
    result = notes.pull_feishu_notes(db, Client(""), batch_id=batch.id, remote_batch_id="7")
    assert result["imported"] == 0
    cursor = db.scalars(select(UnifiedFinanceControl).where(UnifiedFinanceControl.key.like("feishu_note_cursor:%"))).one()
    assert cursor.payload == {"text": "", "row_version": 0}
    assert store.latest_notes(db, "input_components")["reserve:1"]["note"] == "AI软件订阅"


def test_feishu_concurrent_erp_note_preserves_both_and_exposes_conflict(finance_db_session, monkeypatch):
    fixture_catalog(monkeypatch)
    db = finance_db_session
    raw, batch = prepare(db)
    client = Client("AI软件订阅")
    notes.pull_feishu_notes(db, client, batch_id=batch.id, remote_batch_id="7")
    save(db, batch, "营销推广", 1)
    client.text = "样品开发"
    result = notes.pull_feishu_notes(db, client, batch_id=batch.id, remote_batch_id="7")
    assert len(result["conflicts"]) == 1
    assert store.latest_notes(db, "input_components")["reserve:1"]["note"] == "营销推广"
    assert notes.note_statuses(db, "input_components")["reserve:1"]["note_state"] == "conflict"
    conflict = db.scalars(select(UnifiedFinanceControl).where(UnifiedFinanceControl.key.like("feishu_note_conflict:%"))).one()
    assert conflict.payload["remote_text"] == "样品开发"
    state = notes.note_statuses(db, "input_components")["reserve:1"]
    assert state["remote_note"] == "样品开发" and state["local_note"] == "营销推广"
    client.text = "营销推广"
    notes.pull_feishu_notes(db, client, batch_id=batch.id, remote_batch_id="7")
    assert notes.note_statuses(db, "input_components").get("reserve:1", {}).get("note_state") != "conflict"


def test_unannotated_blank_rows_create_no_shadow_cursors(finance_db_session, monkeypatch):
    fixture_catalog(monkeypatch)
    db = finance_db_session
    raw, batch = prepare(db)
    notes.pull_feishu_notes(db, Client(""), batch_id=batch.id, remote_batch_id="7")
    assert not db.scalars(select(UnifiedFinanceControl).where(UnifiedFinanceControl.key.like("feishu_note_cursor:%"))).all()


class WritableClient(Client):
    def __init__(self, text="", unknown=False, apply_unknown=True):
        super().__init__(text)
        self.writes = []
        self.unknown = unknown
        self.apply_unknown = apply_unknown
        self.check_claim = lambda: None
    def table_path(self, table): return "/owned/" + table
    def request(self, method, path, **kwargs):
        if method == "GET": return {"record": self.records("review")[0]}
        self.check_claim()
        change = kwargs["json"]["records"][0]
        self.writes.append(deepcopy(change))
        assert change["record_id"] == "rec1" and set(change["fields"]) == {"你的备注"}
        if not self.unknown or self.apply_unknown:
            self.text = change["fields"]["你的备注"]
        if self.unknown: raise TimeoutError("unknown")
        return {}


def test_erp_note_never_writes_human_feishu_column(finance_db_session, monkeypatch):
    fixture_catalog(monkeypatch)
    db = finance_db_session
    raw, batch = prepare(db)
    save(db, batch, "AI软件订阅"); db.commit()
    client = WritableClient()
    notes.pull_feishu_notes(db, client, batch_id=batch.id, remote_batch_id=7); db.commit()
    report = notes.push_feishu_notes(db, client, batch_id=batch.id, remote_batch_id=7, checkpoint_db=db.commit)
    assert report["pushed"] == 0 and client.text == ""
    assert report["state"] == "disabled_human_note_column_read_only"
    notes.push_feishu_notes(db, client, batch_id=batch.id, remote_batch_id=7, checkpoint_db=db.commit)
    assert len(client.writes) == 0
    resolution = notes.apply_notes(db, raw)["normalized"]["note_resolutions"][0]
    assert resolution["note_text"] == "AI软件订阅" and resolution["note_origin"] == "erp"


@pytest.mark.parametrize("landed", [True, False])
def test_unknown_note_write_is_read_back_never_replayed(finance_db_session, monkeypatch, landed):
    fixture_catalog(monkeypatch)
    db = finance_db_session
    raw, batch = prepare(db)
    note = save(db, batch, "AI软件订阅"); db.commit()
    client = WritableClient(unknown=True, apply_unknown=landed)
    notes.pull_feishu_notes(db, client, batch_id=batch.id, remote_batch_id=7); db.commit()
    key = "feishu_note_push:" + store.digest(["review", "rec1"])[:40]
    notes._issue_control(db, key, {"state":"unknown", "table_key":"input_components", "row_id":"reserve:1",
        "note_id":note.id, "row_version":note.revision, "after":note.note}, note.revision)
    client.text = note.note if landed else ""
    assert notes.note_statuses(db, "input_components")["reserve:1"]["note_state"] == "sync_unknown"
    notes.pull_feishu_notes(db, client, batch_id=batch.id, remote_batch_id=7)
    notes.push_feishu_notes(db, client, batch_id=batch.id, remote_batch_id=7, checkpoint_db=db.commit)
    assert not client.writes
    assert (store.control(db,key).payload["state"] == "confirmed") is landed


def test_remote_note_changed_since_pull_is_not_overwritten(finance_db_session, monkeypatch):
    fixture_catalog(monkeypatch)
    db = finance_db_session
    raw, batch = prepare(db)
    save(db, batch, "AI软件订阅"); db.commit()
    client = WritableClient()
    notes.pull_feishu_notes(db, client, batch_id=batch.id, remote_batch_id=7); db.commit()
    client.text = "样品开发"
    result = notes.push_feishu_notes(db, client, batch_id=batch.id, remote_batch_id=7, checkpoint_db=db.commit)
    assert result["pushed"] == 0 and not client.writes and client.text == "样品开发"
    result = notes.pull_feishu_notes(db, client, batch_id=batch.id, remote_batch_id=7)
    assert result["conflicts"]


def test_unresolved_conflict_is_financial_blocker_and_advances_global_revision_once(finance_db_session, monkeypatch):
    fixture_catalog(monkeypatch)
    db = finance_db_session
    raw, batch = prepare(db)
    save(db, batch, "AI软件订阅"); db.commit()
    client = Client("样品开发")
    before = store.control(db, "publication").revision
    notes.pull_feishu_notes(db, client, batch_id=batch.id, remote_batch_id=7)
    changed = store.control(db, "publication").revision
    assert changed > before
    notes.pull_feishu_notes(db, client, batch_id=batch.id, remote_batch_id=7)
    assert store.control(db, "publication").revision == changed
    applied = notes.apply_notes(db, raw)
    assert any(g["code"] == "note_concurrent_conflict" and g["blocking"] for g in applied["normalized"]["gaps"])
    assert not calculate(applied)["can_publish"]


def test_unknown_write_blocks_snapshot_and_resolution_invalidates_revision(finance_db_session, monkeypatch):
    fixture_catalog(monkeypatch)
    db = finance_db_session
    raw, batch = prepare(db)
    note = save(db, batch, "AI软件订阅"); db.commit()
    client = WritableClient(unknown=True)
    notes.pull_feishu_notes(db, client, batch_id=batch.id, remote_batch_id=7); db.commit()
    before = store.control(db, "publication").revision
    key = "feishu_note_push:" + store.digest(["review", "rec1"])[:40]
    notes._issue_control(db,key,{"state":"unknown","table_key":"input_components","row_id":"reserve:1",
        "note_id":note.id,"row_version":note.revision,"after":note.note},note.revision)
    assert store.control(db, "publication").revision > before
    assert any(g["code"] == "note_write_unknown" for g in notes.apply_notes(db, raw)["normalized"]["gaps"])
    before = store.control(db, "publication").revision
    client.text = note.note
    notes.pull_feishu_notes(db, client, batch_id=batch.id, remote_batch_id=7)
    assert store.control(db, "publication").revision > before
    assert not any(g["code"] == "note_write_unknown" for g in notes.apply_notes(db, raw)["normalized"]["gaps"])


def test_remote_edit_cannot_be_overwritten_even_at_former_claim_boundary(finance_db_session, monkeypatch):
    fixture_catalog(monkeypatch)
    db = finance_db_session
    raw, batch = prepare(db)
    save(db,batch,"AI软件订阅");db.commit()
    client=WritableClient("样品开发")
    def concurrent_edit(): client.text="人工刚填写的新备注"
    report=notes.push_feishu_notes(db,client,batch_id=batch.id,remote_batch_id=7,checkpoint_db=concurrent_edit)
    assert report["pushed"] == 0 and not client.writes
    assert client.text == "样品开发"


def test_retired_owned_row_notes_read_original_batch_unowned_rows_ignored(finance_db_session, monkeypatch):
    fixture_catalog(monkeypatch)
    db = finance_db_session
    raw, batch = prepare(db)
    old = batch.id
    client = Client("AI软件订阅")
    client.state = {"tables": {"review": {}}, "rolling": {"review": {"rows": {
        "input_components:reserve:1": {"record_id": "retired1", "batch_id": old}}}}}
    client.records = lambda table: [
        {"record_id": "retired1", "fields": {"记录编号": f"{old}:input_components:reserve:1", "批次": str(old), "你的备注": client.text}},
        {"record_id": "foreign1", "fields": {"记录编号": "7:input_components:reserve:1", "批次": "7", "你的备注": "营销推广"}}]
    first = notes.pull_feishu_notes(db, client, batch_id=7, remote_batch_id=7)
    assert first["retired_imported"] == 1 and first["unowned_ignored"] == 1
    client.text = "样品开发"
    again = notes.pull_feishu_notes(db, client, batch_id=7, remote_batch_id=7)
    assert again["retired_imported"] == 1
    assert store.latest_notes(db, "input_components")["reserve:1"]["note"] == "样品开发"


def test_retired_owned_row_with_missing_source_is_explicit_blocker(finance_db_session, monkeypatch):
    fixture_catalog(monkeypatch)
    db = finance_db_session
    raw, batch = prepare(db)
    client = Client("AI软件订阅")
    client.state = {"tables": {"review": {}}, "rolling": {"review": {"rows": {
        "input_components:reserve:1": {"record_id": "rec1", "batch_id": 7}}}}}
    report = notes.pull_feishu_notes(db, client, batch_id=batch.id, remote_batch_id=8)
    assert len(report["source_missing"]) == 1 and report["retired_checked"] == 1
    assert any(g["code"] == "note_concurrent_conflict" for g in notes.apply_notes(db, raw)["normalized"]["gaps"])


def test_historical_month_note_keeps_canonical_months_identity(finance_db_session):
    db=finance_db_session
    raw=snapshot();raw['normalized']['orders'][0]['month']='2025-12'
    raw,batch=prepare(db,raw)
    row=notes.save_note(db,batch_id=batch.id,table_key='months',row_id='2025-12',note='这一期有补充单据',
                        expected_revision=0,author='tester')
    assert row.table_key=='months' and row.row_id=='2025-12'
    context=store.control(db,f'note_context:{row.id}').payload
    assert context['table_key']=='months'


def test_fixed_note_matches_only_rule_active_months():
    base={'id':'old','category':'房租','start_month':'2027-01','end_month':'2027-12',
          'active_from_month':'2027-01','active_until_month':'2027-06','frequency':'total','amount_cents':4000000}
    current={**base,'id':'new','active_from_month':'2027-07','active_until_month':'2027-12','amount_cents':4800000}
    choices=notes._fixed_candidates({'fixed_expenses':[base,current]},'房租','2027-08')
    assert choices==[{'id':'fixed:new:2027-08','limit_cents':400000}]
