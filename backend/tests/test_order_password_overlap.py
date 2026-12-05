"""Password callback during historical supplementation uses the same durable batch."""
import hashlib
import json
from datetime import datetime, timedelta, timezone

import pytest

from app.models.import_file import ImportedFile
from app.services import agent_ingest_service as ai, web_agent_service as web
from app.services import historical_order_daily as history

CN = timezone(timedelta(hours=8))


@pytest.mark.parametrize("callback,extra_pending", [(True, False), (False, False), (True, True)])
def test_export_terminal_visible_before_ingest_and_history(db_session, monkeypatch, tmp_path, callback, extra_pending):
    monkeypatch.setattr(ai, "OUTPUT_DIR", tmp_path)
    monkeypatch.setattr(web, "ensure_online", lambda *a, **k: {"online": True})
    monkeypatch.setattr(web, "list_tasks", lambda *a, **k: {"tasks": []})
    monkeypatch.setattr(web, "request_stop", lambda *a, **k: {"ok": True})
    monkeypatch.setattr(ai.yulibao_service, "refresh_estimated_balance", lambda *a, **k: {})
    identity = {}
    artifacts = []

    def run(db, task, variables):
        identity.update(variables)
        return {"ok": True, "job": "one-job"}

    def wait(*args, **kwargs):
        for role in ("orders", "sales_detail", "shipping"):
            path = tmp_path / identity["order_business_date"] / "taobao" / (role + ".xlsx")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(role.encode())
            artifacts.append({"path": path.relative_to(tmp_path).as_posix(), "report": role,
                              "sha256": hashlib.sha256(path.read_bytes()).hexdigest()})
        receipt = {"version": 1, "status": "done", **{k: identity[k] for k in
                   ("order_batch_id", "order_attempt_id", "order_business_date")},
                   "artifacts": artifacts}
        root = tmp_path / "order-runs"
        root.mkdir()
        (root / (identity["order_attempt_id"] + ".json")).write_text(json.dumps(receipt))
        return {"status": "done", "result": {"ok": True,
                "downloads": [str(tmp_path / x["path"]) for x in artifacts],
                "reports": [{"report": x["report"], "ok": True,
                             "downloads": [str(tmp_path / x["path"])]} for x in artifacts]}}

    def add(db, artifact, status):
        db.add(ImportedFile(kind="taobao", original_filename=artifact["report"] + ".xlsx",
               stored_path=str(tmp_path / artifact["path"]), file_hash=artifact["sha256"],
               created_at=datetime.now(CN).astimezone(timezone.utc),
               row_summary={"agent_status": status, "agent_report_role": artifact["report"],
                            "automation_batch_id": identity["order_batch_id"]}))
        db.commit()

    def ingest(db, **kwargs):
        # This used to still be "running" until the full historical supplement ended.
        saved = ai.latest_order_pull_evidence(db)
        assert saved["tasks"][0]["status"] == "done"
        assert saved["order_attempt_id"] == identity["order_attempt_id"]
        for artifact in artifacts:
            add(db, artifact, "pending_password" if artifact["report"] == "shipping" else "imported")
        denied = ai.finalize_order_pull_after_shipping_password(db, resolved_artifacts=["shipping.xlsx"])
        assert denied["reason"] == "shipping_password_still_pending"
        return {"pending": 1 + int(extra_pending), "errors": 0, "imported": 2,
                "pending_password_files": ["shipping.xlsx"] + (["other.xlsx"] if extra_pending else []),
                "files": [{"path": x["path"], "status": "pending_password" if x["report"] == "shipping"
                           else "imported"} for x in artifacts] +
                         ([{"path": "other.xlsx", "status": "pending_password"}] if extra_pending else [])}

    def supplement(db):
        if callback:
            add(db, artifacts[-1], "imported")
            closed = ai.finalize_order_pull_after_shipping_password(db, resolved_artifacts=["shipping.xlsx"])
            assert closed["completed"]
        return {"done": True}

    monkeypatch.setattr(web, "run_task", run)
    monkeypatch.setattr(web, "wait_job", wait)
    monkeypatch.setattr(ai, "run_ingest", ingest)
    monkeypatch.setattr(history, "run_daily", supplement)
    result = ai.orchestrate(db_session, force_orders=True, orders_only=True, quiet=True,
                           manual_request_key="same-request")
    assert result["ingest"]["pending"] == (0 if callback else 1) + int(extra_pending)
    if callback:
        assert result["ingest_before_password_closeout"]["pending"] == 1 + int(extra_pending)
        assert result["ingest"]["resolved_after_scan"] == 1
        assert result["order_pull_completion"]["order_batch_id"] == identity["order_batch_id"]
        assert ai.order_data_fresh(db_session, not_before_hour=0)
        if extra_pending:
            assert result["ingest"]["files"][-1]["status"] == "pending_password"
            # Orchestrate scopes this list to its own manifest before the refresh;
            # the unrelated pending scan entry and count above must still survive.
            assert result["ingest"]["pending_password_files"] == []
    else:
        assert "order_pull_completion" not in result


@pytest.mark.parametrize("invalid", ["missing", "wrong_batch", "hash", "role", "task", "errors"])
def test_refresh_does_not_clear_unverified_imports(db_session, monkeypatch, tmp_path, invalid):
    from copy import deepcopy
    now = datetime.now(CN)
    batch = "orders-" + now.strftime("%Y%m%d") + "-" + "a" * 32
    attempt = "b" * 32
    roles = {"orders.xlsx": "orders", "sales.xlsx": "sales_detail", "shipping.xlsx": "shipping"}
    artifacts = []
    monkeypatch.setattr(ai, "OUTPUT_DIR", tmp_path)
    for name, role in roles.items():
        p = tmp_path / now.date().isoformat() / "taobao" / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(name.encode())
        digest = hashlib.sha256(p.read_bytes()).hexdigest()
        artifacts.append({"path": p.relative_to(tmp_path).as_posix(), "report": role, "sha256": digest})
        if invalid == "missing" and role == "shipping":
            continue
        db_session.add(ImportedFile(kind="taobao", original_filename=name, stored_path=str(p),
            file_hash="bad" if invalid == "hash" else digest,
            created_at=now.astimezone(timezone.utc), row_summary={"agent_status": "imported",
            "agent_report_role": "orders" if invalid == "role" else role,
            "automation_batch_id": "other" if invalid == "wrong_batch" else batch}))
    result = {"started_at": now.isoformat(), "manual_recovery": True, "order_batch_id": batch,
              "order_attempt_id": attempt, "order_business_date": now.date().isoformat(),
              "tasks": [{"task": "taobao_orders", "status": "running" if invalid == "task" else "done",
                         "artifacts": list(roles), "artifact_roles": roles}],
              "ingest": {"pending": 1, "errors": 1 if invalid == "errors" else 0,
                         "files": [{"path": "shipping.xlsx", "status": "pending_password"}]}}
    root = tmp_path / "order-runs"
    root.mkdir()
    (root / (attempt + ".json")).write_text(json.dumps({"version": 1, "status": "done",
        "order_batch_id": batch, "order_attempt_id": attempt, "order_business_date": now.date().isoformat(),
        "artifacts": artifacts}))
    ai._save_json(db_session, ai.KEY_ORCH_STATE, result)
    db_session.commit()
    before = deepcopy(result)
    ai._refresh_order_ingest_after_password(db_session, result)
    assert result == before
