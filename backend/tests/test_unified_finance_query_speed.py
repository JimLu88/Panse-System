"""Exercise the real SQLite plans as well as paging and note precedence."""
from datetime import datetime

import pytest
from sqlalchemy import event
from sqlalchemy.orm import Session

from app.models.unified_finance import UnifiedFinanceBatch, UnifiedFinanceControl, UnifiedFinanceNote
from app.services import unified_finance_notes as notes
from tests.test_unified_finance_api import get_result, workspace


@pytest.mark.parametrize("verified", [True, False])
def test_page_seeks_one_dataset_and_note_namespaces(workspace, verified):
    rows = [{"id": key, "amount_cents": i} for i, key in enumerate(["z", "a", "b", "10", "2"])]
    batch = workspace.seed(datasets={"cash_treatment": rows,
        "components": [{"id": str(i)} for i in range(1100)]})
    if verified:
        with Session(workspace.shadow) as db:
            db.get(UnifiedFinanceBatch, batch).verified_at = datetime.now()
            db.commit()
    plans = []

    @event.listens_for(workspace.shadow, "before_cursor_execute")
    def inspect_query(conn, cursor, statement, params, ctx, many):
        if not statement.startswith("SELECT"):
            return
        if "FROM unified_finance_rows" in statement or "FROM unified_finance_control" in statement:
            plans.extend(r[-1] for r in cursor.execute("EXPLAIN QUERY PLAN " + statement, params))

    r = get_result(workspace, batch, "foundation_02", offset=1, limit=2)
    assert r.status_code == 200
    assert [v["id"] for v in r.json()["rows"]] == ["a", "b"]
    assert r.json()["total"] == 5
    assert any("batch_id=? AND table_key=?" in item for item in plans)
    assert sum("key>? AND key<?" in item for item in plans) == 3
    # A legacy draft also checks whether a first Feishu receipt exists.
    # That guard reads only the key index, never archived payloads.
    for item in plans:
        if "SCAN unified_finance_" in item:
            assert not verified and "SCAN unified_finance_control USING COVERING INDEX" in item, plans


@pytest.mark.parametrize("name", ["note_latest_outcome", "feishu_note_active_conflict", "feishu_note_push"])
def test_literal_key_prefix_and_original_order(workspace, name):
    with Session(workspace.shadow) as db:
        keys = [name+":z", name+":a", name+":10", name+":2"]
        unrelated = [name+";x", name+"9", name.replace("_", "x")+":x", "other:"+name]
        db.add_all(UnifiedFinanceControl(key=k, payload={}) for k in keys+unrelated)
        db.flush()
        assert [r.key for r in notes._status_controls(db, name)] == keys


def test_same_row_in_two_tables_and_last_conflict_wins(workspace):
    with Session(workspace.shadow) as db:
        for i, key in enumerate(["cash_treatment", "components", "cash_treatment"], 1):
            db.add(UnifiedFinanceNote(table_key=key, row_id="r", revision=i,
                    note=str(i), origin="erp", author="test"))
        db.flush()
        assert len(notes._latest(db)) == 2
        assert list(notes._latest(db, "cash_treatment")) == [("cash_treatment","r")]
        for suffix, text in [("z","first"), ("a","second")]:
            db.add(UnifiedFinanceControl(key="feishu_note_active_conflict:"+suffix,
                   payload={"table_key":"cash_treatment","row_id":"r","remote_text":text}))
        db.flush()
        assert notes.note_statuses(db, "components") == {}
        current = notes.note_statuses(db, "cash_treatment")["r"]
        assert (current["note_state"], current["local_note"], current["remote_note"]) == ("conflict","3","second")
