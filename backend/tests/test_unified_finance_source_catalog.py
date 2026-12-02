"""Read-only catalog source bindings: provenance, unknowns and data minimization."""
from copy import deepcopy
from datetime import date
from decimal import Decimal
import json

import pytest
from sqlalchemy import (JSON, Column, Integer, MetaData, Numeric, String, Table,
                        create_engine, event)
from sqlalchemy.orm import Session

from app.services.unified_finance_source_catalog import (
    CATALOG_TABLE_COLUMNS, RECON_RULES, SOURCE_TABLES,
    build_catalog_sources, capture_catalog_tables,
)


def frozen(**tables):
    return {"source_version": "source-sha", "as_of": "2026-12-03", "tables": tables}


@pytest.fixture()
def minimal_db():
    engine = create_engine("sqlite:///:memory:")
    with Session(engine) as db:
        yield db
    engine.dispose()


def test_whole_existing_schema_safe_capture_and_39_bindings(db_session):
    captured = capture_catalog_tables(db_session)
    assert set(CATALOG_TABLE_COLUMNS) - captured.keys() == {"recon_snapshots"}
    assert captured["catalog_business_relationship_status"][0]["runtime_verified"] is False
    all_sources = build_catalog_sources(snapshot=frozen(**captured))
    assert len(all_sources) == 39
    assert len([key for key in all_sources if key.startswith("source__reconciliation__")]) == 15
    assert all_sources["source__prepay_ledger"]["source_table"] == "prepay_ledgers"


def test_capture_never_selects_secret_or_contact_fields(minimal_db):
    meta = MetaData()
    users = Table("users", meta, Column("id", Integer, primary_key=True),
                  Column("role", String), Column("is_active", Integer),
                  Column("password_hash", String), Column("email", String),
                  Column("token", String))
    customers = Table("customers", meta, Column("id", Integer, primary_key=True),
                      Column("tier", String), Column("phone", String), Column("name", String))
    meta.create_all(minimal_db.get_bind())
    minimal_db.execute(users.insert(), {"id": 1, "role": "admin", "is_active": 1,
                       "password_hash": "PRIVATE_PASSWORD", "email": "PRIVATE_EMAIL", "token": "PRIVATE_TOKEN"})
    minimal_db.execute(customers.insert(), {"id": 1, "tier": "gold", "phone": "PRIVATE_PHONE", "name": "PRIVATE_NAME"})
    minimal_db.commit()
    statements, commits = [], []
    engine = minimal_db.get_bind()
    event.listen(engine, "before_cursor_execute", lambda c, u, sql, p, x, many: statements.append(sql))
    event.listen(engine, "commit", lambda c: commits.append(True))
    connection = minimal_db.connection()
    captured = capture_catalog_tables(minimal_db)
    assert minimal_db.connection() is connection
    public = build_catalog_sources(snapshot=frozen(**captured))
    assert "PRIVATE_" not in json.dumps({"capture": captured, "public": public})
    data_selects = [sql for sql in statements if sql.lstrip().upper().startswith("SELECT") and
                    ("FROM users" in sql or "FROM customers" in sql)]
    assert len(data_selects) == 2
    assert all(secret not in " ".join(data_selects) for secret in ("password_hash", "email", "token", "phone", "customers.name"))
    assert all(sql.lstrip().split()[0].upper() in {"SELECT", "PRAGMA"} for sql in statements)
    assert commits == []
    system = public["source__system_status"]["rows"]
    assert system[0]["record_count"] == 1 and "users:1" not in json.dumps(system)
    assert public["source__customer_status"]["rows"][0]["record_count"] == 1


def test_quote_projection_reads_only_named_scalar_leaves(minimal_db):
    meta = MetaData()
    chat = Table("ai_chat_logs", meta, Column("id", Integer, primary_key=True),
                 Column("action_type", String), Column("model", String), Column("extra", JSON),
                 Column("user_message", String), Column("ai_response", String))
    meta.create_all(minimal_db.get_bind())
    minimal_db.execute(chat.insert(), [
        {"id": 1, "action_type": "custom_quote", "model": "model", "extra": {
            "final_price": "123.45", "anchor": 100, "spec": 120.25,
            "custom": False, "source": "v2_quote_both", "secret": "PRIVATE_EXTRA"},
            "user_message": "PRIVATE_PROMPT", "ai_response": "PRIVATE_RESPONSE"},
        {"id": 2, "action_type": "chat", "model": "model", "extra": {
            "final_price": "PRIVATE_NON_QUOTE", "source": "PRIVATE_NON_QUOTE"},
            "user_message": "PRIVATE_OTHER", "ai_response": "PRIVATE_OTHER"},
        {"id": 3, "action_type": "custom_quote", "model": "model", "extra": {
            "spec": {"phone": "PRIVATE_NESTED"}, "custom": "PRIVATE_TEXT", "source": "private customer"},
            "user_message": "PRIVATE_OTHER", "ai_response": "PRIVATE_OTHER"},
    ])
    minimal_db.commit()
    statements = []
    event.listen(minimal_db.get_bind(), "before_cursor_execute", lambda c, u, sql, p, x, many: statements.append(sql))
    captured = capture_catalog_tables(minimal_db)
    assert "PRIVATE_" not in json.dumps(captured)
    selects = [sql for sql in statements if "FROM ai_chat_logs" in sql]
    assert len(selects) == 1 and "JSON_EXTRACT" in selects[0]
    assert "user_message" not in selects[0] and "ai_response" not in selects[0]
    public = build_catalog_sources(snapshot=frozen(**captured))
    rows = public["source__custom_quote_logs"]["rows"]
    assert len(rows) == 2
    assert rows[0]["quote_final_price_cents"] == 12345
    assert rows[0]["quote_anchor_cents"] == 10000
    assert rows[0]["quote_spec_cents"] == 12025
    assert rows[0]["quote_custom_cents"] is None
    assert rows[1]["quote_spec_cents"] is None and rows[1]["quote_custom_cents"] is None


def test_capture_rejects_pending_orm_changes(db_session):
    from app.models.auth import User
    db_session.add(User(username="pending", password_hash="never-write", role="admin"))
    with pytest.raises(ValueError, match="requires_clean_session"):
        capture_catalog_tables(db_session)


@pytest.mark.parametrize("table,columns", [
    ("prepay_ledgers", ["id", "pay_date"]),
    ("sales_daily_rollup", ["id", "day", "revenue", "cost"]),
    ("delivery_notes", ["id", "delivery_date"]),
    ("ai_chat_logs", ["id", "action_type"]),
])
def test_schema_drift_in_accounting_fields_is_rejected(minimal_db, table, columns):
    meta = MetaData()
    Table(table, meta, *[Column(name, Integer, primary_key=name == "id") for name in columns])
    meta.create_all(minimal_db.get_bind())
    with pytest.raises(ValueError, match="catalog_source_schema_missing:" + table):
        capture_catalog_tables(minimal_db)


def test_missing_table_is_not_connected_empty_or_zero_cost():
    missing = build_catalog_sources(snapshot=frozen())["source__prepay_ledger"]
    empty = build_catalog_sources(snapshot=frozen(prepay_ledgers=[]))["source__prepay_ledger"]
    assert missing["status"] == "source_missing" and missing["missing_tables"] == ["prepay_ledgers"]
    assert empty["status"] == "connected_empty" and empty["missing_tables"] == []
    assert "未当作零记录" in missing["message"]


def test_historical_reconciliation_filter_keeps_unknown_difference():
    entries = [{"id": index, "snap_date": "2026-11-30", "rule": rule,
                "total_diff_abs": None if index == 1 else "12.30", "ok_count": 2,
                "warning_count": 1, "error_count": 0} for index, rule in enumerate(RECON_RULES, 1)]
    data = build_catalog_sources(snapshot=frozen(recon_snapshots=entries))
    for index, rule in enumerate(RECON_RULES, 1):
        envelope = data["source__reconciliation__" + rule]
        assert envelope["financial_status"] == "historical_reconciliation_only"
        assert len(envelope["rows"]) == 1 and envelope["rows"][0]["rule"] == rule
        assert envelope["rows"][0]["total_diff_abs_cents"] == (None if index == 1 else 1230)
    assert len(data["source__recon_snapshots"]["rows"]) == 15


def test_absent_rule_has_no_claim_of_zero_difference():
    envelope = build_catalog_sources(snapshot=frozen(recon_snapshots=[]))["source__reconciliation__ledger_check"]
    assert envelope["status"] == "connected_empty"
    assert "不代表0差异" in envelope["message"]


def test_supplier_delivery_headers_and_lines_have_distinct_identifiers():
    data = build_catalog_sources(snapshot=frozen(
        delivery_notes=[{"id": 1, "total_amount": "20.10"}],
        delivery_note_lines=[{"id": 1, "delivery_note_id": 1, "amount": "20.10"}]))
    rows = data["source__supplier_deliveries"]["rows"]
    assert {row["id"] for row in rows} == {"delivery_notes:1", "delivery_note_lines:1"}
    assert rows[0]["total_amount_cents"] == 2010 and rows[1]["amount_cents"] == 2010


def test_summary_redacts_non_financial_identities_and_text_from_frozen_data():
    snapshot = frozen(users=[{"id": 71, "role": "admin", "is_active": True, "username": "PRIVATE_USER"}],
                      customers=[{"id": 72, "tier": "gold", "phone": "PRIVATE_PHONE"}],
                      ai_knowledge=[{"id": 73, "exception_type": "gap", "model": "model", "solution_text": "PRIVATE_SOLUTION"}],
                      field_changes=[{"id": 74, "table_name": "orders", "field": "status", "source": "import", "new_value": "PRIVATE_NEW"}],
                      import_jobs=[{"id": 75, "entity_type": "orders", "status": "ok", "filename": "PRIVATE_FILE"}])
    before = deepcopy(snapshot)
    datasets = build_catalog_sources(snapshot=snapshot)
    assert snapshot == before
    output = json.dumps(datasets)
    assert "PRIVATE_" not in output
    assert all(identity not in output for identity in ("users:71", "customers:72", "ai_knowledge:73", "field_changes:74", "import_jobs:75"))


def test_forecast_and_producibility_only_claim_inputs():
    tables = {name: [] for name in ("orders", "order_details", "products", "sales_daily_rollup", "bom_lines", "part_inventory", "product_inventory", "materials")}
    data = build_catalog_sources(snapshot=frozen(**tables))
    for name in ("forecast_results", "producibility_results"):
        envelope = data["source__" + name]
        assert envelope["financial_status"] == "source_inputs_only"
        assert envelope["status"] == "connected" and len(envelope["rows"]) == 4
        assert all(row["status"] == "source_input" for row in envelope["rows"])
        assert all("amount_cents" not in row for row in envelope["rows"])


@pytest.mark.parametrize("value,expected", [(None, None), (True, None), ("NaN", None),
    ("Infinity", None), ("unknown", None), ("0", 0), ("1.005", 101), ("-1.005", -101),
    ("90071992547410", None), (Decimal("12.34"), 1234)])
def test_amounts_are_integer_cents_and_unknown_never_defaults_zero(value, expected):
    data = build_catalog_sources(snapshot=frozen(prepay_ledgers=[{"id": 1, "amount": value}]))
    assert data["source__prepay_ledger"]["rows"][0]["amount_cents"] == expected


@pytest.mark.parametrize("snapshot", [None, {}, {"source_version": "x"}, {"as_of": "2026-12-03"}])
def test_snapshot_identity_is_required(snapshot):
    with pytest.raises(ValueError, match="catalog_snapshot_identity_required"):
        build_catalog_sources(snapshot=snapshot)


def test_missing_record_identity_rejected():
    with pytest.raises(ValueError, match="catalog_source_identity_missing:prepay_ledgers"):
        build_catalog_sources(snapshot=frozen(prepay_ledgers=[{"amount": "1"}]))


def test_sales_rollup_never_claims_current_profit():
    data = build_catalog_sources(snapshot=frozen(sales_daily_rollup=[
        {"id": 1, "day": date(2026, 11, 1), "revenue": "100", "cost": "20", "net_profit": "80"}]))
    assert data["source__sales_daily_rollup"]["financial_status"] == "historical_rollup_not_current_profit"
    assert data["source__sales_daily_rollup"]["rows"][0]["net_profit_cents"] == 8000
